import json
import os
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from qa_poc.config import ModelBrowserSettings
from qa_poc.dashboard import Dashboard, Project, create_app, protect


def settings(tmp_path):
    return ModelBrowserSettings(_env_file=None, llm_api_key="model-secret-789", runs_dir=tmp_path / "runs")


@pytest.mark.skipif(os.name != "nt", reason="Windows credential encryption")
def test_encrypted_project_roundtrip_keeps_secrets_out_of_responses(tmp_path):
    cfg = settings(tmp_path)
    app = create_app(cfg, tmp_path / "control")
    with TestClient(app) as client:
        assert client.get("/api/projects").status_code == 401
        client.get("/")
        target = {"app_url":"https://example.test","browser_request":{"target":{"url":"https://example.test"},
                  "objective":{"description":"Check catalog","expected_outcomes":["Catalog"]}}}
        project = client.post("/api/projects", json={**target, "name": "Secure project", "secret_updates": {"llm_api_key": "new-secret"}}).json()
        assert "new-secret" not in json.dumps(project)
        assert project["secrets_configured"]["llm_api_key"]
        disk = (tmp_path / "control/projects.bin").read_bytes()
        assert b"new-secret" not in disk
        assert b"Secure project" not in disk
        saved_id = project["id"]
        assert client.put(f"/api/projects/{saved_id}", json={**target, "name": "Renamed", "secret_updates": {"llm_api_key": ""}}).status_code == 200
        # The same OS account can reload it; blank fields retain saved credentials.
        loaded = Dashboard(cfg, tmp_path / "control")
        assert loaded.browser_settings_for(saved_id)[1].llm_api_key.get_secret_value() == "new-secret"
        public = client.get("/api/projects").text
        for secret in ("new-secret", "owner-secret-123", "other-secret-456", "model-secret-789"):
            assert secret not in public
        malformed = client.post("/api/projects", json={"max_actions": "secret-invalid-value"})
        assert malformed.status_code == 422
        assert "secret-invalid-value" not in malformed.text


def test_control_plane_rejects_cross_origin_and_non_json_requests(tmp_path):
    with TestClient(create_app(settings(tmp_path), tmp_path / "control")) as client:
        client.get("/")
        assert client.post("/api/stop", json={}, headers={"Origin": "https://untrusted.example"}).status_code == 403
        assert client.post("/api/stop", content="").status_code == 415
        assert client.post("/api/stop", json={}).json()["status"] == "IDLE"
        assert client.get("/", headers={"Host": "untrusted.example"}).status_code == 403
        assert "frame-ancestors 'none'" in client.get("/").headers["Content-Security-Policy"]


def test_reports_serve_real_evidence_and_reject_traversal(tmp_path):
    cfg = settings(tmp_path)
    folder = cfg.runs_dir / "run_123456abcdef"
    folder.mkdir(parents=True)
    report = {"assertions": [{"rule_id": "LOGIN_PROTECTED", "outcome": "PASS"}], "execution_mode": "llm"}
    (folder / "report.json").write_text(json.dumps(report))
    (folder / "screenshots").mkdir()
    (folder / "screenshots/check.png").write_bytes(b"test-evidence")
    (folder / "browser_evidence").mkdir()
    (folder / "browser_evidence/initial_observation.json").write_text('{"title": "Catalog"}', encoding="utf-8")
    secret = tmp_path / "private.json"
    secret.write_text('{"secret":"private"}')
    with TestClient(create_app(cfg, tmp_path / "control")) as client:
        client.get("/")
        data = client.get("/api/runs/run_123456abcdef/report").json()
        assert data["report"] == report
        assert set(data["evidence"]) == {"screenshots/check.png", "browser_evidence/initial_observation.json"}
        assert client.get(f"/api/runs/{folder.name}/artifacts/browser_evidence/initial_observation.json").json() == {"title": "Catalog"}
        assert client.get("/api/runs/run_123456abcdef/artifacts/screenshots/check.png").content == b"test-evidence"
        assert client.get("/api/runs/run_123456abcdef/artifacts/..%2F..%2Fprivate.json").status_code == 404
        assert client.get("/api/runs/invalid/report").status_code == 404


def test_pdf_appends_source_code_only_for_matched_findings():
    from qa_poc.report_pdf import report_document

    unmatched = {"rule_id": "no_source", "diagnosis": {"source": None}}
    report = {"bug_candidates": [unmatched]}
    baseline = report_document("run", "QA", report)
    assert "Source Code" not in baseline
    report["bug_candidates"].extend([
        {"rule_id": "suspected", "diagnosis": {
            "root_cause_status": "LIKELY",
            "explanation": "The replay points to this comparison.",
            "source": {"file": "src/check.py", "lines": [{"line": 10, "text": "    if total < minimum:"}]},
        }},
        {"rule_id": "verified", "diagnosis": {
            "root_cause_status": "VERIFIED",
            "source": {"file": "src/app.py", "lines": [{"line": 20, "text": "    raise ValueError()"}]},
        }},
    ])
    assert "src/check.py" not in report_document("run", "QA", report)
    original, source_section = report_document("run", "QA", report, include_source=True).split("<h2>Source Code</h2>")
    assert "no_source" in original and "no_source" not in source_section
    assert "suspected (Suspected)" in source_section and "verified (Verified)" in source_section
    assert "src/check.py" in source_section and "10 |     if total &lt; minimum:" in source_section
    assert "The replay points to this comparison." in source_section
    assert "src/app.py" in source_section and "20 |     raise ValueError()" in source_section


@pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires Chromium PDF printing")
def test_client_report_pdf_is_downloadable_only_from_local_session(tmp_path):
    from qa_poc.report_pdf import report_document

    cfg = settings(tmp_path)
    folder = cfg.runs_dir / "run_123456abcdef"
    folder.mkdir(parents=True)
    report = {"target": {"url": "https://internal.example"}, "assertions": [
        {"rule_id": "api_status", "workflow_id": "api", "outcome": "PASS", "actual": "private raw value"},
        {"rule_id": "browser_title", "workflow_id": "browser", "outcome": "FAIL"},
    ], "cleanup": {"outcome": "PASS"}, "bug_candidates": [{"rule_id": "browser_title", "diagnosis": {
        "source": {"file": "src/fixture.py", "lines": [{"line": 6, "text": "title = 'Fixture'"}]},
    }}]}
    document = report_document(folder.name, "<QA>", report)
    assert "&lt;QA&gt;" in document and "api_status" in document
    assert "private raw value" not in document and "internal.example" not in document
    endpoint = f"/api/runs/{folder.name}/report.pdf"
    with TestClient(create_app(cfg, tmp_path / "control")) as client:
        assert client.get(endpoint).status_code == 401
        assert client.get(endpoint + "?include_source=true").status_code == 401
        client.get("/")
        assert client.get(endpoint).status_code == 404
        (folder / "report.json").write_text(json.dumps(report))
        response = client.get(endpoint)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["content-disposition"] == f'attachment; filename="qa-report-{folder.name}.pdf"'
        assert response.content.startswith(b"%PDF-")
        source_pdf = client.get(endpoint + "?include_source=true")
        assert source_pdf.status_code == 200
        assert source_pdf.content.startswith(b"%PDF-") and source_pdf.content != response.content
        assert (folder / "report-with-source.pdf").is_file()


def test_dashboard_recovers_worker_heartbeat_and_can_stop_it(tmp_path):
    cfg = settings(tmp_path)
    root = tmp_path / "dashboard"
    run = root / "run_123456abcdef"
    run.mkdir(parents=True)
    import time
    (run / "worker.json").write_text(json.dumps({"status": "RUNNING", "heartbeat": time.time()}))
    dashboard = Dashboard(cfg, root)
    assert dashboard.running()
    assert dashboard.current_id == run.name
    assert dashboard.stop()["status"] == "STOPPING"
    assert (run / "stop").exists()
