"""Generic website strategy and CLI regression checks."""
import json
import os

import pytest
from pydantic import ValidationError

from qa_poc.cli import run_exit_code
from qa_poc.config import ModelBrowserSettings, model_api_key
from qa_poc.dashboard import Project
from qa_poc.experiments import FixedAction, selection
from qa_poc.browser_workflow import _model_rationale, run_reviewed_workflow
from qa_poc.workflow_contracts import BrowserAction, ModelBrowserAction
from phase_c_sites import functional_site
from test_phase_c import Script, action, config, plan, step


def test_provider_key_from_dotenv(tmp_path, monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_text("GROQ_API_KEY=fixture-dotenv", encoding="utf-8")
    settings = ModelBrowserSettings(_env_file=env, llm_provider="groq", llm_api_key="")
    assert model_api_key(settings) == "fixture-dotenv"
    assert model_api_key(settings.model_copy(update={"llm_provider": "openai"})) == ""


@pytest.mark.parametrize("check,cleanup,code", [
    ("PASS", "PASS", 0), ("FAIL", "PASS", 1), ("PASS", "INCONCLUSIVE", 2),
    ("INCONCLUSIVE", "PASS", 2), ("BLOCKED", "PASS", 2),
])
def test_run_exit_codes(check, cleanup, code):
    result = {"assertions": [{"outcome": check}], "cleanup": {"outcome": cleanup}, "stop_reason": ""}
    assert run_exit_code(result) == code


def test_only_reviewed_website_strategies():
    url = "https://example.test"
    workflow = plan(url, [step("home", "Welcome", [])])
    fields = dict(app_url=url, browser_request=workflow.request, browser_plan=workflow)
    for mode in ("adaptive", "random", "llm"):
        assert Project(mode=mode, **fields).kind == "browser"
    assert Project(mode="fixed", fixed=[FixedAction(step="home", action="check")], **fields)
    with pytest.raises(ValidationError):
        Project(mode="fixed", fixed=[FixedAction(step="home", action="click")], **fields)
    with pytest.raises(ValidationError):
        Project(kind="unknown", **fields)


@pytest.mark.parametrize("basis,visible,ready,status,comparison", [
    ("compare_observed_result", "Results", True, "supported", "match"),
    ("compare_observed_result", "Unavailable", True, "supported", "mismatch"),
    ("compare_observed_result", "Results", False, "unsupported", "unavailable"),
    ("expected_result", "Results", True, "supported", "match"),
    ("expected_result", "Unavailable", True, "unsupported", "mismatch"),
    ("observed_mismatch", "Unavailable", True, "supported", "mismatch"),
    ("observed_mismatch", "Results", True, "unsupported", "match"),
    ("expected_result", "Results", False, "unsupported", "unavailable"),
])
def test_model_verdict_rationale_is_checked_against_the_observation(basis, visible, ready, status, comparison):
    reviewed_step, = plan("https://example.test", [step("search", "Results", [])]).steps
    proposal = ModelBrowserAction(action="check", selection_basis=basis)
    rationale = _model_rationale(proposal, None, reviewed_step, {
        "ready_to_check": ready, "observation": {"visible_text": visible},
    }, [])
    assert rationale.basis == basis
    assert rationale.status == status
    assert rationale.observation_field == "visible_text"
    assert rationale.observed_comparison == comparison


@pytest.mark.parametrize("operation,label,basis,status", [
    ("submit", "Apply filter", "reviewed_input", "unsupported"),
    ("click", "Tags menu", "required_action", "unsupported"),
    ("click", "Show fixture", "required_action", "supported"),
    ("submit", "Apply filter", "required_action", "supported"),
])
def test_model_control_rationale_must_match_the_actual_reviewed_action(operation, label, basis, status):
    reviewed_step, = plan("https://example.test", [step("results", "Existing item", ["click", "submit"],
        readiness={"after_action": "submit", "after_control": {"name": "Apply filter"},
                   "prerequisites": [{"action": "click", "control": {"name": "Show fixture"}}],
                   "conditions": [{"kind": "loading_complete"}]})]).steps
    control = {"ref": "g1-0", "label": label, "disabled": False}
    proposal = ModelBrowserAction(action=operation, ref=control["ref"], selection_basis=basis,
                                  data_key="filter" if basis == "reviewed_input" else "")
    completed = [{"action": "click", "control": {"label": "Show fixture"}}] if operation == "submit" else []
    rationale = _model_rationale(proposal, control, reviewed_step, {"data_keys": ["filter"]}, completed)
    assert rationale.control_ref == control["ref"]
    assert rationale.status == status


def test_model_action_requires_a_public_basis_without_changing_scripted_actions():
    with pytest.raises(ValidationError, match="selection_basis"):
        ModelBrowserAction(action="check")
    legacy_action = BrowserAction(action="check")
    rationale = _model_rationale(legacy_action, None, None, {}, [])
    assert rationale.status == "missing"
    assert rationale.basis is None


def test_adaptive_ignores_disabled_controls_and_uses_fresh_references():
    workflow = plan("https://example.test", [step("search", "Results", ["click"])])
    chooser = selection(workflow, "adaptive")["chooser"]
    controls = [dict(label=label, role="button", input_type="button", ref=str(i), disabled=i == 0)
                for i, label in enumerate(["Search", "Help", "Search records"])]
    payload = dict(step_id="search", step="Search records", observation={"controls": controls},
                   actions=["click"], data_keys=[])
    choice, ranked, count = chooser.choose_ranked(payload)
    assert choice.ref == "2"
    assert count == 2
    assert [(row.control_ref, row.score) for row in ranked] == [("2", 62), ("1", 60)]
    assert "Goal words in control label: +2" in ranked[0].reasons
    controls[2]["ref"] = "new-2"
    payload["actions"].append("check")
    choice, ranked, _ = chooser.choose_ranked(payload)
    assert choice.ref == "1"
    assert ranked[-1].control_ref == "new-2"
    assert ranked[-1].reasons == ["Already proposed in this step"]
    assert chooser.choose(None, "ui_explorer", payload)[0].action == "check"


def test_adaptive_label_overlap_comparison_changes_only_the_label_score():
    from qa_poc.experiments import AdaptiveChooser

    controls = [{"label": label, "role": "link", "input_type": "", "ref": label, "disabled": False}
                for label in ("Help", "Catalog records")]
    payload = {"step_id": "records", "step": "Open catalog records", "observation": {"controls": controls},
               "actions": ["click"], "data_keys": []}
    enabled, enabled_rows, enabled_count = AdaptiveChooser().choose_ranked(payload)
    disabled, disabled_rows, disabled_count = AdaptiveChooser(label_overlap=False).choose_ranked(payload)
    assert enabled_count == disabled_count == 2
    assert enabled.ref == "Catalog records" and disabled.ref == "Help"
    assert {row.control_ref: row.score for row in enabled_rows} == {"Catalog records": 62, "Help": 60}
    assert {row.control_ref: row.score for row in disabled_rows} == {"Catalog records": 60, "Help": 60}


@pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires Chromium")
def test_adaptive_run_writes_ranked_actions_and_observation_gate(tmp_path):
    with functional_site("library") as (url, _, _):
        reviewed_step = step("reservation", "Book reservation", ["click"],
                             gate={"field": "path", "match": "equals", "value": "/reservation"})
        reviewed_step["goal"] = "Reserve a book"
        workflow = plan(url, [reviewed_step])
        report, folder = run_reviewed_workflow(config(tmp_path), workflow, **selection(workflow, "adaptive"))
    assert report["assertions"][0]["outcome"] == "PASS"
    assert report["llm_execution"] == "NOT_REQUESTED"
    first, second, *_ = [json.loads(line) for line in (folder / report["decision_trace"]).read_text(
        encoding="utf-8").splitlines()]
    assert first["blocked_operations"] == {"check": "Reviewed observation gate has not been met"}
    assert first["ranked_action_count"] == 3
    assert first["ranked_actions"][0]["score"] == 63
    assert first["ranked_actions"][0]["operation"] == first["selected_operation"] == "click"
    observation, = first["evidence_refs"]
    controls = json.loads((folder / observation).read_text(encoding="utf-8"))["controls"]
    winner_ref = first["ranked_actions"][0]["control_ref"]
    assert next(control["label"] for control in controls if control["ref"] == winner_ref) == "Reserve a book"
    assert second["selected_operation"] == "check"
    assert "blocked_operations" not in second


@pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires Chromium")
def test_scripted_login_trace_links_ordered_preconditions_to_successful_actions(tmp_path):
    with functional_site("library") as (url, counts, _):
        workflow = plan(url + "/signin", [step("login", "Library member welcome", ["fill", "submit"],
            needs_login=True, readiness={"after_action": "submit", "after_control": {"name": "Enter library"},
                "prerequisites": [
                    {"action": "fill", "control": {"name": "Member ID"}, "data_key": "username"},
                    {"action": "fill", "control": {"name": "PIN"}, "data_key": "password"},
                ], "conditions": [{"kind": "loading_complete"}, {"kind": "location", "path": "/login"}]})])
        chooser = Script([action("submit", "Enter library"), action("fill", "Member ID", data_key="username"),
                          action("fill", "PIN", data_key="password"), action("submit", "Enter library")])
        report, folder = run_reviewed_workflow(config(tmp_path), workflow, chooser=chooser,
            credentials={"default": {"username": "reader@example.test", "password": "demo-pass"}})
    assert counts["/login"] == 1
    assert report["assertions"][0]["outcome"] == "PASS"
    assert report["llm_execution"] == "NOT_REQUESTED"
    trace = (folder / report["decision_trace"]).read_text(encoding="utf-8")
    assert "demo-pass" not in trace and "reader@example.test" not in trace
    early, member, pin, submit, *_ = map(json.loads, trace.splitlines())
    assert early["requested_operation"] == "submit"
    assert early["selected_operation"] is None
    assert early["rejection_reason"] == early["blocked_operations"]["submit"]
    assert pin["prerequisite_action_ids"] == [member["action_id"]]
    assert submit["prerequisite_action_ids"] == [member["action_id"], pin["action_id"]]
    assert submit["selected_operation"] == "submit"
    assert submit["blocked_operations"] == {"check": "Reviewed readiness must be established after the trigger"}


@pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires Chromium")
def test_satisfied_gate_preserves_unexpected_evidence_on_stall(tmp_path):
    with functional_site("library", reservation_heading="Reservation unavailable") as (url, _, _):
        workflow = plan(url, [step("reservation", "Book reservation", ["click", "reload"],
                                   gate={"field": "path", "match": "equals", "value": "/reservation"})])
        script = Script([action("click", "Reserve a book")] + [action("reload")] * 6)
        result, _ = run_reviewed_workflow(config(tmp_path), workflow, chooser=script)
        check = result["assertions"][0]
        assert check["outcome"] == "FAIL"
        assert "Reservation unavailable" in check["actual"]
