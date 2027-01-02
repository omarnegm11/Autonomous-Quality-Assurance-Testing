from .contracts import Capability, CoverageOutcome, IssueCategory, RequirementCoverage, RequirementResult, RunIssue
from .schemas import Check, Outcome
from .storage import SPECIALIST_DECISIONS_FILE


def available_evidence(board, folder):
    root = folder.resolve()
    return {record.artifact for record in board.evidence if
            (root / record.artifact).resolve().is_relative_to(root) and (root / record.artifact).is_file()}


def summarize_coverage(board, known_evidence):
    if board.plan is None or board.plan.requirements is None:
        return RequirementCoverage(status="unmapped"), CoverageOutcome.UNMAPPED
    priority = (CoverageOutcome.FAIL, CoverageOutcome.BLOCKED, CoverageOutcome.INCONCLUSIVE,
                CoverageOutcome.UNTESTED, CoverageOutcome.PASS)
    results = []
    for mapping in board.plan.requirements:
        if mapping.unsupported_reason is not None:
            outcome = CoverageOutcome.UNTESTED
        else:
            checks = [board.assertions[check_id] for check_id in mapping.check_ids]
            outcomes = {
                CoverageOutcome(check.outcome.value)
                if check.outcome in (Outcome.BLOCKED, Outcome.INCONCLUSIVE)
                or (check.evidence_refs and all(ref in known_evidence for ref in check.evidence_refs))
                else CoverageOutcome.INCONCLUSIVE
                for check in checks
            }
            outcome = next(status for status in priority if status in outcomes)
        results.append(RequirementResult(
            id=mapping.id, outcome_index=mapping.outcome_index,
            expected=board.plan.objective.expected_outcomes[mapping.outcome_index],
            check_ids=mapping.check_ids, reason=mapping.unsupported_reason, outcome=outcome))
    objective = next(status for status in priority if any(row.outcome == status for row in results))
    return RequirementCoverage(status="mapped", requirements=results), objective


def specialist_activity(board, store, role):
    events = [event for event in board.action_history if event["proposal"]["agent"] == role]
    decisions = [decision for decision in getattr(store, "specialist_decisions", ()) if decision.role == role]
    model = [decision for decision in decisions if decision.source == "model" and decision.provider_call_id]
    fixed = [decision for decision in decisions if decision.source == "deterministic" and decision.selected_operation]
    activity = {**board.agent_status.get(role, {}), "executed_actions": len(events),
        "successful_actions": sum(event["result"]["ok"] for event in events),
        "model_decisions": len(model), "accepted_model_decisions": sum(bool(decision.selected_operation) for decision in model),
        "deterministic_operations": len(fixed), "check_ids": list(dict.fromkeys(
            [decision.check_id for decision in decisions] + [event["proposal"]["goal_id"] for event in events])),
        "evidence_refs": list(dict.fromkeys(
            [ref for decision in decisions for ref in decision.evidence_refs]
            + [ref for event in events for ref in event["result"]["evidence_refs"]]))}
    if events or model or fixed:
        return activity
    specs = list(board.assertion_specs.values())
    if role == "api_explorer" and not any(spec.workflow_id == "api" for spec in specs):
        reason = "No reviewed independent API checks"
    elif role == "auth_db_explorer" and not any(
        spec.required_capabilities & {Capability.AUTHENTICATION, Capability.DATABASE} for spec in specs
    ):
        reason = "No reviewed sign-in flow or database checks"
    elif role == "diagnosis" and not board.failures:
        reason = "No assertion mismatch eligible for investigation"
    elif role == "ui_explorer" and not any(spec.workflow_id == "browser" for spec in specs):
        reason = "No reviewed browser interactions"
    else:
        reason = "No eligible operation executed; see check status and stopping issues"
    return {**activity, "inactivity_reason": reason}


def report(board, store, cleanup):
    for rule in board.target_rules:
        spec = board.assertion_spec(rule)
        if rule not in board.assertions:
            unmet = board.unmet_dependencies(rule)
            board.assertions[rule] = Check(rule_id=rule, workflow_id=spec.workflow_id,
                outcome=Outcome.BLOCKED if "setup" in board.stop_reason.lower() or unmet else Outcome.INCONCLUSIVE,
                expected=spec.expected, actual={"reason": board.stop_reason or "Not exercised",
                    **({"dependencies": unmet} if unmet else {})})
    known_evidence = available_evidence(board, store.folder)
    coverage, objective_outcome = summarize_coverage(board, known_evidence)
    issues = list(board.issues)
    unavailable = {check.rule_id for check in board.assertions.values() if check.outcome in (Outcome.PASS, Outcome.FAIL)
                   and (not check.evidence_refs or any(ref not in known_evidence for ref in check.evidence_refs))}
    for rule in board.target_rules:
        if rule in unavailable:
            issues.append(RunIssue(category=IssueCategory.INSUFFICIENT_EVIDENCE, stage="report",
                                   code="assertion_evidence_unavailable", check_id=rule))
    first_failure = next((issue for issue in issues if issue.category != IssueCategory.CANCELLATION), None)
    bugs = []
    for rule in board.failures:
        diagnosis = board.diagnoses.get(rule, {})
        related_refs = list(board.assertions[rule].evidence_refs)
        attempts = diagnosis.get("replay", [])
        if attempts and not diagnosis:
            diagnosis = {"rule_id": rule, "replay": attempts, "reproduction_attempts": len(attempts),
                         "behavioral_status": "OBSERVED", "root_cause_status": "UNCONFIRMED",
                         "uncertainty": "Investigation ended before the final diagnosis."}
        reproduction = "NOT_ATTEMPTED"
        if attempts:
            reproduction = attempts[-1].get("outcome") or "NOT_REPRODUCED"
            if any(attempt.get("reproduced") or attempt.get("outcome") == "REPRODUCED" for attempt in attempts):
                reproduction = "REPRODUCED"
        if {a.get("reproduced") for a in attempts} >= {True, False}:
            reproduction = "INCONSISTENT"
        diagnosis_evidence = any(ref in known_evidence for ref in diagnosis.get("evidence_refs", []))
        source_hint = diagnosis_evidence and diagnosis.get("root_cause_status") == "LIKELY"
        if rule in unavailable:
            level = "UNVERIFIED_ASSERTION"
        elif source_hint:
            level = "LIKELY_SOURCE_LOCATION" if reproduction == "REPRODUCED" else "REVIEWED_SOURCE_HINT"
        elif diagnosis_evidence and reproduction == "REPRODUCED":
            level = "REPRODUCED_BEHAVIOR"
        else:
            level = "OBSERVED_MISMATCH"
        for event in board.action_history:
            args = event["proposal"]["arguments"]
            if (args.get("rule_id") == rule
                    or event["result"]["action_id"] == board.assertions[rule].action_id):
                related_refs.extend(event["result"]["evidence_refs"])
        bugs.append({"run_id": board.run_id, "workflow_id": board.assertions[rule].workflow_id, "rule_id": rule,
            "app_version": board.app_version, "source_commit": board.source_commit,
            "test_role": board.assertion_spec(rule).test_role,
            "assertion": board.assertions[rule].model_dump(mode="json"),
            "behavioral_status": diagnosis.get("behavioral_status", "OBSERVED"),
            "root_cause_status": diagnosis.get("root_cause_status", "UNCONFIRMED"),
            "evidence_level": level, "reproduction_outcome": reproduction, "independent_cause": "NOT_ESTABLISHED",
            "diagnosis": diagnosis, "evidence_refs": list(dict.fromkeys(related_refs)), "cleanup": cleanup})
    data = {"run_id": board.run_id, "execution_mode": board.mode, "target_rules": board.target_rules,
        "llm_execution": "ATTEMPTED_SEE_TRACE" if board.mode == "browser_llm" else "NOT_REQUESTED",
        "target": board.target.model_dump(mode="json") if board.target else None,
        "objective": board.plan.objective.model_dump(mode="json") if board.plan else None,
        "capabilities": sorted(capability.value for capability in board.capabilities),
        "evidence": [record.model_dump(mode="json") for record in board.evidence],
        "stop_reason": board.stop_reason, "app_version": board.app_version,
        "execution_status": board.execution_status.value, "objective_outcome": objective_outcome.value,
        "requirement_coverage": coverage.model_dump(mode="json"),
        "issues": [issue.model_dump(mode="json") for issue in issues],
        "first_failure": first_failure.model_dump(mode="json") if first_failure else None,
        "stopping_issue": board.stopping_issue.model_dump(mode="json") if board.stopping_issue else None,
        "source_commit": board.source_commit, "source_verified": board.source_verified,
        "assertions": [c.model_dump(mode="json") for c in board.assertions.values()],
        "bug_candidates": bugs, "budgets_used": board.budgets, "cleanup": cleanup,
        "agent_reviews": board.agent_reviews,
        "agent_activity": {role: specialist_activity(board, store, role)
            for role in ("ui_explorer", "api_explorer", "auth_db_explorer", "diagnosis")},
        "limitations": ["This run did not use a live model"] if board.mode != "browser_llm" else ["Bounded exploration does not prove universal correctness"]}
    if (store.folder / SPECIALIST_DECISIONS_FILE).is_file():
        data["decision_trace"] = SPECIALIST_DECISIONS_FILE
    store.write("assertions.json", data["assertions"])
    store.write("report.json", data)
    return data
