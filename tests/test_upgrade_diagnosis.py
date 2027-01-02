import json
import os
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from qa_poc import browser_workflow
from qa_poc.dashboard import create_app
from qa_poc.config import ModelBrowserSettings, model_api_key
from qa_poc.contracts import Capability
from qa_poc.deep_contracts import VerificationProfile
from qa_poc.deep_verification import DiagnosisChoice, Support
from qa_poc.evaluators import save_evidence
from qa_poc.report_pdf import report_document
from qa_poc.reporting import report as build_report
from qa_poc.schemas import Blackboard
from qa_poc.source_verification import SourceVerifier
from qa_poc.storage import FileStore
from qa_poc.workflow_contracts import BrowserAction, ReviewedWorkflow
from test_phase_c import Script, action, config, plan, step
from test_upgrade_api import api, site

integration = pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires local Chromium")


@integration
@pytest.mark.parametrize("matching_revision", [True, False], ids=["matched-source", "wrong-build"])
def test_fresh_replays_report_inconsistent_behavior(tmp_path, matching_revision):
    from phase_e_sites import serve

    root = tmp_path / "source"
    root.mkdir()
    source = b"<!doctype html><title>Service delayed</title>"
    (root / "status.html").write_bytes(source)
    manifest = json.dumps({"version": "fixture-r2", "files": {"status": {
        "path": "status.html", "sha256": sha256(source).hexdigest(), "literal": "Service delayed",
    }}}).encode()
    (root / "source-manifest.json").write_bytes(manifest)
    digest = sha256(manifest).hexdigest()
    pages = iter(["Service delayed", "Service delayed", "Service available"])

    def respond(method, path, query, data, headers):
        if path == "/version":
            revision = "fixture-r2" if matching_revision else "fixture-r3"
            return 200, {"version": revision, "manifest_sha256": digest}, {}
        if path == "/":
            return 200, f"<!doctype html><title>{next(pages)}</title>", {}
        return 404, "", {}

    with serve(respond) as url:
        workflow = plan(url, [step("status", "Service available", [], field="title")])
        verification = VerificationProfile(replay_failures=True, replay_attempts=2, source={
            "root": str(root), "version_path": "/version", "manifest_sha256": digest, "hints": {"status": "status"},
        })
        report, folder = browser_workflow.run_reviewed_workflow(config(tmp_path), workflow,
            chooser=Script([action("check")]), verification=verification)

    finding, = report["bug_candidates"]
    diagnosis = finding["diagnosis"]
    first, second = diagnosis["replay"]
    assert [row["attempt"] for row in (first, second)] == [1, 2]
    assert first["actual"] == "Service delayed" and second["actual"] == "Service available"
    assert [row["outcome"] for row in (first, second)] == ["REPRODUCED", "NOT_REPRODUCED"]
    assert finding["reproduction_outcome"] == finding["behavioral_status"] == "INCONSISTENT"
    assert finding["independent_cause"] == "NOT_ESTABLISHED"
    assert report["source_verified"] == matching_revision
    assert report["app_version"] == ("fixture-r2" if matching_revision else "")
    assert finding["evidence_level"] == ("REVIEWED_SOURCE_HINT" if matching_revision else "OBSERVED_MISMATCH")
    if matching_revision:
        assert diagnosis["source"]["file"] == "status.html" and diagnosis["source"]["line"] == 1
    else:
        assert "source" not in diagnosis
        assert finding["root_cause_status"] == "UNCONFIRMED"
    assert first["observation_ref"] != second["observation_ref"]
    assert all((folder / row["observation_ref"]).is_file() for row in (first, second))
    assert all((folder / ref).is_file() for ref in diagnosis["evidence_refs"])


def test_replay_attempt_limit_preserves_legacy_profile():
    from pydantic import ValidationError

    assert "replay_attempts" not in VerificationProfile(replay_failures=True).model_dump()
    with pytest.raises(ValidationError, match="Multiple attempts require reviewed failure replay"):
        VerificationProfile(replay_attempts=2)
    with pytest.raises(ValidationError, match="less than or equal to 3"):
        VerificationProfile(replay_failures=True, replay_attempts=4)


def test_source_collection_covers_failures_beyond_replay_limit(tmp_path):
    rules = [f"check_{i}" for i in range(1, 8)]
    workflow = plan("http://127.0.0.1:8917/", [step(rule, "Expected", []) for rule in rules])
    board = Blackboard(run_id="run_123456abcdef", mode="browser_scripted", target=workflow.request.target)
    board.register_plan(workflow.assertion_plan())
    board.capabilities.add(Capability.BROWSER)
    store = FileStore(tmp_path / "runs", board, secret_values=("fixture-secret",))
    for rule in rules:
        ref = save_evidence(board, store, "browser_evidence", rule, {"actual": "Found heading"})
        board.record_assertion(rule, False, "Expected", "Found heading", [ref], rule)

    raw = b"<header>\n<h1>Found heading</h1>\n<!-- fixture-secret -->\n</header>\n"
    (tmp_path / "index.html").write_bytes(raw)
    manifest = json.dumps({"version": "fixture-1", "files": {"heading": {
        "path": "index.html", "sha256": sha256(raw).hexdigest(), "literal": "<h1>Found heading</h1>",
    }}}).encode()
    (tmp_path / "source-manifest.json").write_bytes(manifest)
    digest = sha256(manifest).hexdigest()
    version_reads = []

    def version(path):
        version_reads.append(path)
        return 200, {"version": "fixture-1", "manifest_sha256": digest}

    profile = VerificationProfile(replay_failures=True, source={
        "root": str(tmp_path), "version_path": "/version.json", "manifest_sha256": digest,
        "hints": {rule: "heading" for rule in rules[2:]},
    })
    browser = SimpleNamespace(board=board, store=store, check_stop=lambda: None,
                              config=SimpleNamespace(max_actions=60))
    support = Support(browser, profile, "", "")
    support.source = SourceVerifier(profile.source, version)
    replays = []

    def replay(rule):
        replays.append(rule)
        return {"outcome": "REPRODUCED"}

    support.checks_and_diagnosis(replay)
    assert version_reads == ["/version.json"]
    assert replays == ["check_1", "check_2", "check_3"]
    result = build_report(board, store, {})
    findings = {finding["rule_id"]: finding for finding in result["bug_candidates"]}
    assert sum("source" in finding["diagnosis"] for finding in findings.values()) == 5
    assert findings["check_3"]["evidence_level"] == "LIKELY_SOURCE_LOCATION"
    assert findings["check_6"]["evidence_level"] == "REVIEWED_SOURCE_HINT"
    assert findings["check_7"]["reproduction_outcome"] == "NOT_ATTEMPTED"
    assert "source" not in findings["check_1"]["diagnosis"]
    assert "[REDACTED]" in findings["check_7"]["diagnosis"]["source"]["lines"][-1]["text"]
    document = report_document(board.run_id, "Fixture", result, include_source=True)
    assert document.count("(Suspected)") == 5
    assert "fixture-secret" not in document
    client_pdf = report_document(board.run_id, "Fixture", result)
    assert "Found heading" not in client_pdf and "Source availability" not in client_pdf


@pytest.mark.skipif(os.getenv("QA_LIVE_DIAGNOSIS") != "1", reason="Explicit live provider smoke only")
def test_hosted_followups_ground_api_and_diagnosis_choices(tmp_path):
    cfg = ModelBrowserSettings(runs_dir=tmp_path, max_seconds=90, max_actions=24, max_model_tokens=15000,
                               llm_rate_limit_retries=0, llm_max_retry_wait_seconds=5)
    assert cfg.llm_provider == "groq" and model_api_key(cfg), "Configure the local Groq settings"
    assert not cfg.llm_base_url or urlsplit(cfg.llm_base_url).hostname == "api.groq.com"
    with site() as (url, counts, _):
        readiness = {"timeout_ms": 1500, "conditions": [{"kind": "loading_complete"}]}
        workflow = plan(url, [step("ui", "Fixture", [], field="title", readiness=readiness),
                              step("ui_controls", "Sign in", [], readiness=readiness)])
        reviewed = workflow.model_dump(mode="json")
        reviewed["requirements"] = [
            {"id": "fixture_available", "outcome_index": 0,
             "check_ids": ["ui", "ui_controls", "public_status", "catalog_status"]},
            {"id": "fixture_controls", "outcome_index": 1, "check_ids": ["ui_controls"]},
        ]
        workflow = ReviewedWorkflow.model_validate(reviewed)
        profile = VerificationProfile(checks=[
            api("public_status", "/public", status=201, depends_on=["ui"], after_browser_step="ui"),
            api("catalog_status", "/catalog", status=202, depends_on=["ui"], after_browser_step="ui"),
        ], replay_failures=True, prioritize_replay=True, prioritize_checkpoint_api=True, optional_api_reads=[
            {"id": "left", "after_check": "public_status", "path": "/left", "purpose": "Check related service metadata"},
            {"id": "right", "after_check": "public_status", "path": "/right", "purpose": "Check catalog metadata"},
        ])
        report, folder = browser_workflow.run_reviewed_workflow(cfg, workflow, verification=profile)
    trace = [json.loads(line) for line in (folder / "specialist_decisions.jsonl").read_text().splitlines()]
    followups = [row for row in trace if row["action_id"] in {
        "prioritize_checkpoint", "optional_public_status", "prioritize_correlation", "prioritize_replay"}]
    assert {row["action_id"] for row in followups} == {
        "prioritize_checkpoint", "optional_public_status", "prioritize_correlation", "prioritize_replay"}
    for row in followups:
        assert row["source"] == "model" and row["provider_call_id"]
        assert row["selected_operation"] in row["allowed_operations"]
        rationale = row["model_rationale"]
        assert rationale["status"] == "supported"
        assert rationale["basis"] in rationale["option"]["selection_bases"]
        assert all((folder / ref).is_file() for ref in row["evidence_refs"])
        if row["action_id"] == "prioritize_correlation":
            assert len(row["evidence_refs"]) == 2
    decision = next(row for row in followups if row["action_id"] == "prioritize_replay")
    assert decision["selected_operation"] in {"public_status", "catalog_status"}
    replayed = [row for row in trace if row["action_id"].startswith("replay_")]
    assert replayed[0]["check_id"] == decision["selected_operation"]
    assert counts["/public"] == counts["/catalog"] == 2
    assert report["execution_status"] == "FINISHED"
    assert report["budgets_used"]["model_tokens"] > 0


@integration
@pytest.mark.parametrize("requested,expected,candidate_count", [
    ("api_second", "api_second", 2), ("outside", "ui", 2), (None, "ui", 1),
])
def test_prioritize_only_eligible_replays(tmp_path, monkeypatch, requested, expected, candidate_count):
    requests = []
    monkeypatch.setattr(browser_workflow, "model_api_key", lambda _: "fixture-provider")

    def factory(_, schema):
        def invoke(messages, **_):
            if schema is DiagnosisChoice:
                requests.append(json.loads(messages[-1].content))
                parsed = DiagnosisChoice(check_id=requested, selection_basis="reviewed_source_hint")
                call = "diagnosis-fixture"
            else:
                parsed = BrowserAction(action="check", ref="")
                call = "browser-fixture"
            return {"parsed": parsed, "raw": SimpleNamespace(tool_calls=[{"id": call}], usage_metadata={})}
        return SimpleNamespace(invoke=invoke)

    monkeypatch.setattr(browser_workflow, "structured_model", factory)
    with site() as (url, counts, _):
        workflow = plan(url, [step("ui", "Different title", [], field="title")])
        checks = [api("api_second", "/public", status=201)] if candidate_count > 1 else []
        profile = VerificationProfile(checks=checks, replay_failures=True, prioritize_replay=True)
        report, folder = browser_workflow.run_reviewed_workflow(config(tmp_path), workflow, verification=profile)
    trace = [json.loads(line) for line in (folder / "specialist_decisions.jsonl").read_text().splitlines()]
    order = [row for row in trace if row["action_id"] in {"prioritize_replay", "order_replay"}]
    assert order[-1]["selected_operation"] == expected
    assert order[-1]["source"] == ("model" if requested == expected else "deterministic")
    assert len(requests) == (1 if candidate_count > 1 else 0)
    if requests:
        assert {row["check_id"] for row in requests[0]["options"]} == {"ui", "api_second"}
        assert order[0]["provider_call_id"] == "diagnosis-fixture"
        assert order[0]["model_rationale"]["status"] == "unsupported"
        if requested == expected:
            assert order[0]["model_rationale"]["option"]["reviewed_source_hint"] is False
        assert counts["/public"] == 2
    assert {finding["evidence_level"] for finding in report["bug_candidates"]} == {"REPRODUCED_BEHAVIOR"}
    assert {finding["independent_cause"] for finding in report["bug_candidates"]} == {"NOT_ESTABLISHED"}
    replayed = [row for row in trace if row["action_id"].startswith("replay_")]
    assert replayed[0]["check_id"] == expected


@pytest.fixture
def sample_report():
    mismatch = {"category": "application_mismatch", "stage": "assertion", "code": "assertion_mismatch",
                "check_id": "ui", "evidence_refs": ["browser_evidence/screen.json"]}
    provider = {"category": "provider", "stage": "provider", "code": "rate_limit_wait"}
    return {
        "run_id": "run_123456abcdef", "execution_status": "BLOCKED", "objective_outcome": "FAIL",
        "stop_reason": "Fixture private provider error", "first_failure": mismatch, "stopping_issue": provider,
        "issues": [mismatch, provider],
        "requirement_coverage": {"status": "mapped", "requirements": [
            {"id": "member", "expected": "Private expected text", "outcome": "FAIL", "check_ids": ["ui"]},
            {"id": "external", "expected": "Private external criterion", "outcome": "UNTESTED",
             "check_ids": [], "reason": "No approved connection"}]},
        "assertions": [{"rule_id": "ui", "workflow_id": "browser", "expected": "Expected", "outcome": "FAIL",
                        "actual": "Private observation", "evidence_refs": ["browser_evidence/screen.json"]}],
        "bug_candidates": [{"rule_id": "ui", "evidence_level": "OBSERVED_MISMATCH",
                            "independent_cause": "NOT_ESTABLISHED", "diagnosis": {
                                "replay": [{"attempt": 1, "outcome": "INCONCLUSIVE", "steps": [],
                                            "reason": "Replay unavailable"}]}}],
        "cleanup": {"outcome": "PASS"},
    }


def test_client_document_uses_safe_fields(sample_report):
    document = report_document(sample_report["run_id"], "QA Studio", sample_report)
    for text in ("Requirement coverage", "Objective outcome", "First failure category", "Model provider",
                 "Observed mismatch", "Independent cause", "Untested"):
        assert text in document
    for text in ("Private", "browser_evidence/screen.json", "rate_limit_wait", "No approved connection"):
        assert text not in document


@integration
def test_dashboard_report_renders_coverage_and_actionable_evidence(tmp_path, sample_report, monkeypatch):
    cfg = config(tmp_path / "runs")
    run_id = sample_report["run_id"]
    folder = cfg.runs_dir / run_id
    evidence = folder / "browser_evidence/screen.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text('{"title":"Fixture"}', encoding="utf-8")
    (folder / "report.json").write_text(json.dumps(sample_report), encoding="utf-8")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(Path(cfg.browsers_path).resolve()))
    with TestClient(create_app(cfg, tmp_path / "control")) as client, sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium", headless=True)
        try:
            page = browser.new_page()

            def local_dashboard(route):
                url = urlsplit(route.request.url)
                response = client.get(url.path, params=url.query)
                route.fulfill(status=response.status_code, body=response.content,
                              content_type=response.headers.get("content-type", "text/plain"))

            page.route("http://127.0.0.1:8000/**", local_dashboard)
            page.goto("http://127.0.0.1:8000")
            page.evaluate("(run) => showReport(run)", run_id)
            dialog = page.locator("#report-dialog")
            assert dialog.is_visible()
            details = dialog.inner_text()
            for text in ("First failure", "Final stopping reason", "Requirement coverage", "INCONCLUSIVE"):
                assert text in details
            assert dialog.get_by_text("UNTESTED", exact=True).is_visible()
            assert dialog.get_by_role("link", name="browser_evidence/screen.json").count() >= 2
            assert client.get(f"/api/runs/{run_id}/artifacts/browser_evidence/screen.json").status_code == 200
            pdf = client.get(f"/api/runs/{run_id}/report.pdf")
            assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF-")
        finally:
            browser.close()
