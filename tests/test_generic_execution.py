"""Generic website strategy and CLI regression checks."""
import os

import pytest
from pydantic import ValidationError

from qa_poc.cli import run_exit_code
from qa_poc.config import ModelBrowserSettings, model_api_key
from qa_poc.dashboard import Project
from qa_poc.experiments import FixedAction, selection
from qa_poc.browser_workflow import run_reviewed_workflow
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


def test_adaptive_ignores_disabled_controls_and_uses_fresh_references():
    workflow = plan("https://example.test", [step("search", "Results", ["click"])])
    chooser = selection(workflow, "adaptive")["chooser"]
    controls = [dict(label=label, role="button", input_type="button", ref=str(i), disabled=i == 0)
                for i, label in enumerate(["Search", "Help", "Search records"])]
    payload = dict(step_id="search", step="Search records", observation={"controls": controls},
                   actions=["click"], data_keys=[])
    assert chooser.choose(None, "ui_explorer", payload)[0].ref == "2"
    payload.update(actions=["check"], observation={"controls": []})
    assert chooser.choose(None, "ui_explorer", payload)[0].action == "check"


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
