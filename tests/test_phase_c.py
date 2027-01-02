import json
import os
from pathlib import Path

import pytest

from phase_c_sites import functional_site
from playwright.sync_api import TimeoutError
from qa_poc.browser_actions import FunctionalBrowser, UncertainSubmission
from qa_poc.browser_workflow import run_reviewed_workflow
from qa_poc.config import ModelBrowserSettings
from qa_poc.workflow_contracts import BrowserAction, ReviewedWorkflow


pytestmark = pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires locally installed Chromium")


class Script:
    def __init__(self, instructions):
        self.instructions = iter(instructions)
        self.calls = 0

    def choose(self, browser, role, payload):
        self.calls += 1
        action, label, kwargs = next(self.instructions)
        if action == "stale":
            action = "click"
            browser.page.evaluate("""() => {
                const a = document.querySelector('a');
                a.replaceWith(a.cloneNode(true));
            }""")
        ref = next((c["ref"] for c in payload["observation"]["controls"] if c["label"] == label), "")
        if label:
            assert ref, (label, payload["observation"]["controls"])
        return BrowserAction(action=action, ref=ref, **kwargs), f"fixture-{self.calls}"


def step(id, expected, actions, **other):
    return dict(id=id, goal=id, expected=expected, actions=[*actions, "check"], **other)


def action(name, label="", **kwargs):
    return name, label, kwargs


def plan(url, steps, sessions=("default",), data=None, retain_fixture_data=False):
    return ReviewedWorkflow.model_validate({
        "request": {"target": {"url": url}, "objective": {"description": "Verify a functional workflow",
                    "expected_outcomes": [s["expected"] for s in steps], "test_data": data or {}},
                    "sessions": sessions, "allow_submit": True, "retain_fixture_data": retain_fixture_data},
        "steps": steps,
    })


def config(tmp_path, **kwargs):
    return ModelBrowserSettings(_env_file=None, browsers_path=Path(".local/browsers").resolve(),
                                runs_dir=tmp_path, max_seconds=30, **kwargs)


def launch_reservation():
    return [action("click", "Reserve a book"), action("fill", "Reader name", data_key="reader"),
            action("select", "Pickup branch", data_key="branch"), action("toggle", "Send reminder"),
            action("submit", "Confirm reservation"), action("check")]


def test_native_form_success_failure_dependency_and_stale_recovery(tmp_path):
    with functional_site("library") as (url, counts, submissions):
        workflow = plan(url, [
            step("reservation", "Reservation placed", ["click", "fill", "select", "toggle", "submit"]),
            step("missing", "Payment collected", [], depends_on=["reservation"]),
            step("blocked", "Future step", [], depends_on=["missing"]),
        ], data={"reader": "Demo Reader", "branch": "North"}, retain_fixture_data=True)
        actions = launch_reservation()[:-1]
        chooser = Script([action("stale", "Reserve a book"), *actions[:-1],
                          action("click", "Confirm reservation"), actions[-1], action("reload"), action("check")])
        report, folder = run_reviewed_workflow(config(tmp_path), workflow, chooser=chooser)
        assert [x["outcome"] for x in report["assertions"]] == ["PASS", "FAIL", "BLOCKED"]
        assert report["execution_status"] == "FINISHED"
        assert report["objective_outcome"] == "UNMAPPED"
        assert report["cleanup"]["outcome"] == "PASS"
        assert report["cleanup"]["browser_sessions"]["outcome"] == "PASS"
        assert report["cleanup"]["application_data"] == {"outcome": "RETENTION_INTENDED",
            "authorized_post_attempts": 1, "removal_verified": False}
        assert not (folder / "report.md").exists()
        assert counts["/reserve"] == 1
        assert submissions == [{"reader": ["Demo Reader"], "branch": ["North"], "reminder": ["on"]}]
        trace = (folder / "tool_events.jsonl").read_text()
        assert "Control was replaced" in trace
        assert "Choose one action from the reviewed list" in trace
        assert "verify_observation" in trace
        decisions = [json.loads(line) for line in (folder / "specialist_decisions.jsonl").read_text(
            encoding="utf-8").splitlines()]
        rejected_click, = [decision for decision in decisions if decision.get("rejection_reason", "").startswith(
            "Use action=submit")]
        assert "click" in rejected_click["allowed_operations"]
        assert rejected_click["requested_operation"] == "click"
        assert rejected_click["selected_operation"] is None
        assert any(decision["selected_operation"] == "submit" for decision in decisions)
        assert any(decision.get("blocked_operations", {}).get("submit") ==
                   "Submission was already attempted in this step" for decision in decisions)
        assert report["llm_execution"] == "NOT_REQUESTED"
        assert all((folder/ref).is_file() for x in report["assertions"] for ref in x["evidence_refs"])


@pytest.mark.parametrize("kind", ["library", "studio"])
def test_authentication_isolated_sessions_across_login_implementations(tmp_path, kind):
    credentials = {"member": {"username": "reader@example.test", "password": "demo-pass"}}
    native = kind == "library"
    expected = "Library member welcome" if native else "Studio dashboard ready"
    with functional_site(kind) as (url, counts, _):
        workflow = plan(url, [
            step("login", expected, ["click", "fill", "submit", "wait"], session="member", needs_login=True),
            step("guest", "Signed out", ["click"], session="guest", depends_on=["login"]),
        ], ("member", "guest"))
        login = [action("click", "Member sign in")] if native else []
        user_field = "Member ID" if native else "Email address"
        login += [action("fill", user_field, data_key="username"),
                  action("fill", user_field, data_key="username"),
                  action("fill", "PIN" if native else "Passphrase", data_key="password"),
                  action("submit", "Enter library" if native else "Continue"), action("wait"), action("check")]
        guest = [action("click", "Session state")]
        report, folder = run_reviewed_workflow(config(tmp_path), workflow,
            credentials=credentials, chooser=Script([*login, *guest, action("check")]))
        assert [x["outcome"] for x in report["assertions"]] == ["PASS", "PASS"]
        assert counts["/login"] == 1
        assert "authentication" in report["capabilities"]
        assert "already has the requested value" in (folder / "tool_events.jsonl").read_text(encoding="utf-8")
        assert report["cleanup"]["browser_sessions"]["server_session_revocation"] == "NOT_VERIFIED"
        assert report["cleanup"]["application_data"]["outcome"] == "UNRESOLVED"
        assert all("demo-pass" not in f.read_text(encoding="utf-8") for f in folder.rglob("*.json*"))


def test_uncertain_submission_never_replayed(tmp_path, monkeypatch):
    submit = FunctionalBrowser._submit

    def submit_then_lose_confirmation(self, element, timeout):
        submit(self, element, timeout)
        raise UncertainSubmission("test lost confirmation")

    monkeypatch.setattr(FunctionalBrowser, "_submit", submit_then_lose_confirmation)
    with functional_site("library") as (url, counts, _):
        workflow = plan(url, [step("reservation", "Reservation placed", ["click", "fill", "select", "toggle", "submit"])],
                        data={"reader": "Demo", "branch": "North"})
        report, _ = run_reviewed_workflow(config(tmp_path), workflow, chooser=Script(launch_reservation()))
        assert counts["/reserve"] == 1
        assert report["cleanup"]["application_data"]["outcome"] == "UNRESOLVED"
        assert "uncertain" in report["stop_reason"]
        assert report["assertions"][0]["outcome"] == "INCONCLUSIVE"


def test_cancellation_and_no_progress_are_bounded(tmp_path):
    stop = tmp_path / "stop"
    class Cancel:
        def choose(self, browser, role, payload):
            stop.touch()
            return BrowserAction(action="reload"), "cancel"

    with functional_site("library") as (url, counts, _):
        workflow = plan(url, [step("never", "Unreachable", ["reload"])])
        cancelled, _ = run_reviewed_workflow(config(tmp_path, stop_file=stop), workflow, chooser=Cancel())
        assert cancelled["stop_reason"] == "Stopped by user"
        stop.unlink()
        no_progress, _ = run_reviewed_workflow(config(tmp_path), workflow,
                                               chooser=Script([action("reload")] * 6))
        assert "No progress" in no_progress["stop_reason"]
        assert no_progress["assertions"][0]["outcome"] == "INCONCLUSIVE"
        assert not counts


def test_slow_read_only_navigation_completes_before_run_deadline(tmp_path):
    import time
    from phase_e_sites import serve

    def respond(*_):
        time.sleep(4.2)
        return 200, "<h1>Slow page ready</h1>", {}

    with serve(respond) as url:
        workflow = plan(url, [step("slow_page", "Slow page ready", [])])
        report, _ = run_reviewed_workflow(config(tmp_path), workflow, chooser=Script([action("check")]))
    assert report["assertions"][0]["outcome"] == "PASS"


@pytest.mark.parametrize("timeouts", [1, 2])
def test_initial_navigation_timeout_retries_once_and_reports_its_stage(tmp_path, monkeypatch, timeouts):
    import json

    navigate = FunctionalBrowser.navigate
    attempts = []

    def slow_start(browser, reload=False):
        attempts.append(reload)
        if len(attempts) <= timeouts:
            raise TimeoutError("Internal diagnostics must stay out of the report")
        return navigate(browser, reload)

    monkeypatch.setattr(FunctionalBrowser, "navigate", slow_start)
    with functional_site("library") as (url, counts, _):
        chooser = Script([action("check")])
        workflow = plan(url, [step("library", "Community Library", [])])
        result, folder = run_reviewed_workflow(config(tmp_path), workflow, chooser=chooser)

    assert attempts == [False, False]
    assert not counts
    assert "initial_navigation_retry" in (folder / "browser_events.jsonl").read_text()
    if timeouts == 1:
        assert result["assertions"][0]["outcome"] == "PASS"
        assert chooser.calls == 1
    else:
        assert result["assertions"][0]["outcome"] == "BLOCKED"
        assert chooser.calls == 0
        error = json.loads((folder / "errors.jsonl").read_text())
        assert error["stage"] == "initial navigation"
        assert "did not finish opening" in result["stop_reason"]
        assert "Internal diagnostics" not in error["message"]
