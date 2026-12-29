"""Shared lifecycle for generic website runs."""

from .contracts import ExecutionStatus, IssueCategory, RunIssue
from .reporting import report


class BudgetExpired(RuntimeError):
    def __init__(self, message, *, category=IssueCategory.AGENT_EXECUTION, code="budget_exhausted"):
        super().__init__(message)
        self.category = category
        self.code = code


def run_workflow(board, store, make_adapter, execute, *, browser_headless):
    print(f"Run {board.run_id}; mode={board.mode}; evidence={store.folder}", flush=True)
    report_path = (store.folder / "report.json").resolve()
    print(f"Run data (available when run ends): {report_path}", flush=True)
    print(f"Browser: {'hidden' if browser_headless else 'visible'}", flush=True)
    adapter = None
    interrupted = False
    stage = "setup"
    try:
        store.connect()
        adapter = make_adapter()
        adapter.setup()
        stage = "execution"
        execute(adapter)
        board.execution_status = ExecutionStatus.FINISHED
    except KeyboardInterrupt:
        interrupted = True
        board.stop_reason = "Interrupted by user; cleanup performed"
        board.execution_status = ExecutionStatus.CANCELLED
        board.add_issue(RunIssue(category=IssueCategory.CANCELLATION, stage=stage, code="user_cancelled"),
                        terminal=True)
    except BudgetExpired as exc:
        board.stop_reason = str(exc)
        board.execution_status = (ExecutionStatus.CANCELLED if exc.category == IssueCategory.CANCELLATION
                                  else ExecutionStatus.BLOCKED)
        board.add_issue(RunIssue(category=exc.category, stage=stage, code=exc.code), terminal=True)
    except Exception as exc:
        board.stop_reason = f"Setup/run blocked: {type(exc).__name__}"
        board.execution_status = ExecutionStatus.BLOCKED
        if board.stopping_issue is None:
            category = IssueCategory.CONFIGURATION_ENVIRONMENT if stage == "setup" else IssueCategory.AGENT_EXECUTION
            board.add_issue(RunIssue(category=category, stage=stage, code="unhandled_error"), terminal=True)
        store.append("errors.jsonl", {"error_type": type(exc).__name__, "stage": "run",
            "message": str(exc) if type(exc) is ValueError else None})
    finally:
        cleanup = {"outcome": "NOT_REQUIRED", "records": [], "reservations_released": True}
        try:
            if adapter is not None:
                cleanup = adapter.cleanup()
        except Exception as exc:
            board.reservations.clear()
            cleanup.update(outcome="INCONCLUSIVE", error_type=type(exc).__name__)
            board.add_issue(RunIssue(category=IssueCategory.INSUFFICIENT_EVIDENCE, stage="cleanup",
                                     code="cleanup_unverified"))
        store.write("cleanup.json", cleanup)
        result = report(board, store, cleanup)
        try:
            store.save()
        except Exception as exc:
            board.stop_reason = f"Setup/run blocked: state persistence failed ({type(exc).__name__})"
            if not interrupted and board.execution_status != ExecutionStatus.CANCELLED:
                board.execution_status = ExecutionStatus.BLOCKED
            board.add_issue(RunIssue(category=IssueCategory.CONFIGURATION_ENVIRONMENT, stage="report",
                                     code="state_persistence_failed"), terminal=True)
            store.append("errors.jsonl", {"error_type": type(exc).__name__, "stage": "state persistence"})
            result = report(board, store, cleanup)
        finally:
            store.close()
    counts = {name: sum(c["outcome"] == name for c in result["assertions"]) for name in ("PASS", "FAIL", "BLOCKED", "INCONCLUSIVE")}
    print("Checks: " + ", ".join(f"{name}={count}" for name, count in counts.items()), flush=True)
    print("Agents: " + ", ".join(f"{role}={activity['executed_actions']} tools"
        for role, activity in result["agent_activity"].items()), flush=True)
    print(f"Stop: {board.stop_reason}; cleanup={cleanup['outcome']}", flush=True)
    print(f"Report: {report_path}", flush=True)
    if interrupted:
        raise KeyboardInterrupt
    return result, store.folder
