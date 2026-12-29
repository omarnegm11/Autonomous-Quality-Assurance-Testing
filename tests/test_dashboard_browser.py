import json
import os
import time
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from phase_c_sites import functional_site
from qa_poc.config import ModelBrowserSettings
from qa_poc.dashboard import create_app
from test_phase_c import plan, step


@pytest.fixture(autouse=True)
def disable_real_report_delivery(monkeypatch):
    monkeypatch.setenv("QA_REPORT_CHANNEL", "off")


def config(tmp_path):
    return ModelBrowserSettings(_env_file=None, runs_dir=tmp_path / "runs",
                                browsers_path=Path(".local/browsers").resolve(), llm_api_key="fixture-model-key")


def test_dashboard_browser_requires_approval_and_local_connection_references(tmp_path):
    reviewed = plan("http://127.0.0.1:8200", [step("title", "Library", [], session="member", needs_login=True)],
                    sessions=["member"])
    data = {"plan": reviewed.model_dump(mode="json"), "approved": True}
    with TestClient(create_app(config(tmp_path), tmp_path / "control")) as client:
        assert client.get("/browser-workspace").status_code == 200
        assert client.post("/api/browser/start", json={**data, "approved": False}).status_code == 422
        assert client.post("/api/browser/start", json=data).status_code == 422
        data["credentials"] = {"member": {"username": "GROQ_API_KEY", "password": "QA_BROWSER_TEST"}}
        assert client.post("/api/browser/start", json=data).status_code == 422
        data["credentials"]["member"]["username"] = "QA_BROWSER_MISSING_USER"
        response = client.post("/api/browser/start", json=data)
        assert response.status_code == 400
        assert "fixture-model-key" not in response.text


def test_dashboard_test_account_references_survive_restart_with_local_env(tmp_path, monkeypatch):
    from qa_poc.dashboard_workflows import BrowserLaunch

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("QA_BROWSER_TEST_USER", "process-test-user")
    monkeypatch.delenv("QA_BROWSER_TEST_PASSWORD", raising=False)
    Path(".env").write_text("QA_BROWSER_TEST_USER=file-test-user\nQA_BROWSER_TEST_PASSWORD=fixture-password\n")
    launch = BrowserLaunch(plan=plan("http://127.0.0.1:8200", [
        step("member", "Library", [], session="member", needs_login=True),
    ], sessions=["member"]), approved=True, credentials={
        "member": {"username": "QA_BROWSER_TEST_USER", "password": "QA_BROWSER_TEST_PASSWORD"},
    })
    launch.check_local_references()
    assert launch.resolve_credentials() == {
        "member": {"username": "process-test-user", "password": "fixture-password"},
    }
    monkeypatch.setenv("QA_BROWSER_TEST_PASSWORD", "")
    with pytest.raises(ValueError, match="QA_BROWSER_TEST_PASSWORD") as error:
        launch.check_local_references()
    assert "fixture-password" not in str(error.value)


@pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires real Chromium")
@pytest.mark.skipif(os.name != "nt", reason="Saved projects use Windows DPAPI")
def test_dashboard_browser_worker_completes_without_databases(tmp_path, monkeypatch):
    from test_phase_e_mock import model_server
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    choosing = Event()
    release = Event()

    def choose(payload):
        if payload["observation"]["url"].endswith("/reservation"):
            return {"action": "check"}
        choosing.set()
        assert release.wait(15), "Dashboard did not verify the active preview"
        control = next(item for item in payload["observation"]["controls"] if item["label"] == "Reserve a book")
        return {"action": "click", "ref": control["ref"]}

    with functional_site("library") as (url, counts, _), model_server(choose) as provider:
        cfg = config(tmp_path).model_copy(update={"llm_provider": "openai", "llm_model": "fixture",
                                                 "llm_base_url": provider + "/v1"})
        with TestClient(create_app(cfg, tmp_path / "control")) as client:
            workspace = client.get("/browser-workspace")
            assert 'id="browser-frame"' in workspace.text
            assert 'id="live-pointer"' in workspace.text
            assert 'id="api-checks-section"' in workspace.text
            reviewed = plan(url, [step("reservation", "Book reservation", ["click"],
                                       gate={"field": "path", "value": "/reservation"})])
            draft_request = reviewed.request.model_dump(mode="json")
            saved = client.post("/api/projects", json={
                "name": "Library preview", "kind": "browser", "app_url": url,
                "browser_request": draft_request, "llm_provider": "openai",
                "llm_model": "fixture", "llm_base_url": provider + "/v1",
            })
            assert saved.status_code == 200, saved.text
            project_url = "/api/projects/" + saved.json()["id"]
            draft = client.post(project_url + "/draft", json={})
            assert draft.status_code == 200
            assert draft.json()["steps"][0]["expected"] == "Community Library"
            assert client.post(project_url + "/start", json={"approved": True}).status_code == 400
            body = {k: v for k, v in saved.json().items() if k not in {"id", "review_token", "secrets_configured"}}
            body["browser_plan"] = reviewed.model_dump(mode="json")
            body["browser_verification"] = {"checks": [
                {"layer": "api", "id": "api_status", "path": "/reservation", "status_only": True,
                 "expected": 200, "depends_on": ["reservation"]},
                {"layer": "api", "id": "api_body", "path": "/api/status", "field": ["service", "state"],
                 "expected": "ready"},
                {"layer": "api", "id": "api_wrong_status", "path": "/api/status", "status_only": True,
                 "status": 204, "expected": 204},
            ]}
            body["browser_plan"]["requirements"] = [{"id": "reservation_result", "outcome_index": 0,
                "check_ids": ["reservation", "api_status", "api_body", "api_wrong_status"]}]
            invalid = {**body["browser_plan"], "requirements": [
                {"id": "reservation_result", "outcome_index": 0, "check_ids": ["missing"]}]}
            rejection = client.put(project_url, json={**body, "browser_plan": invalid})
            assert rejection.status_code == 422 and "requirement mappings" in rejection.json()["detail"]
            updated = client.put(project_url, json=body)
            assert updated.status_code == 200, updated.text
            changed_request = {**draft_request, "objective": {
                **draft_request["objective"], "description": "Check a different objective",
            }}
            mismatched = client.put(project_url, json={**body, "browser_request": changed_request})
            assert mismatched.status_code == 422 and "Draft plan" in mismatched.json()["detail"]
            assert client.post(project_url + "/start", json={
                "approved": True, "review_token": saved.json()["review_token"],
            }).status_code == 400
            start = client.post(project_url + "/start", json={
                "approved": True, "review_token": updated.json()["review_token"],
            })
            assert start.status_code == 200, start.text
            run = start.json()["run_id"]
            try:
                assert choosing.wait(40), client.get(f"/api/runs/{run}").json()
                snapshot = client.get(f"/api/runs/{run}").json()
                assert snapshot["status"] in {"STARTING", "RUNNING"}
                assert snapshot["frame"]["session"] == "default"
                frame = client.get(f"/api/runs/{run}/frame")
                assert frame.status_code == 200
                assert frame.headers["content-type"] == "image/jpeg"
                assert frame.content.startswith(b"\xff\xd8") and frame.content.endswith(b"\xff\xd9")
            finally:
                release.set()
            for _ in range(200):
                snapshot = client.get(f"/api/runs/{run}").json()
                if snapshot["status"] in {"COMPLETED", "INTERRUPTED"}:
                    break
                time.sleep(.15)
            report = client.get(f"/api/runs/{run}/report")
            assert report.status_code == 200, snapshot
            data = report.json()
            assert data["delivery"] == {"status": "DISABLED", "channel": "off"}
            assert not (cfg.runs_dir / run / "report.md").exists()
            assert data["report"]["execution_status"] == "FINISHED"
            assert data["report"]["objective_outcome"] == "FAIL"
            assert data["report"]["requirement_coverage"]["status"] == "mapped"
            decisions = [json.loads(line) for line in (cfg.runs_dir / run / "specialist_decisions.jsonl")
                         .read_text(encoding="utf-8").splitlines()]
            assert any(row["source"] == "model" and row["provider_call_id"] for row in decisions)
            assert any(row["source"] == "deterministic" and row["role"] == "api_explorer" for row in decisions)
            checks = {check["rule_id"]: check for check in data["report"]["assertions"]}
            assert {key: check["outcome"] for key, check in checks.items()} == {
                "reservation": "PASS", "api_status": "PASS", "api_body": "PASS", "api_wrong_status": "FAIL",
            }
            assert checks["api_status"]["actual"] == {"status": 200}
            assert checks["api_body"]["actual"] == {"status": 200, "value": "ready"}
            assert checks["api_wrong_status"]["actual"] == {"status": 200}
            assert checks["api_status"]["evidence_refs"]
            assert snapshot["agent_status"]["api_explorer"]["actions"] == 3
            assert "fixture-model-key" not in report.text
            assert counts["/reserve"] == 0
            assert client.get(f"/api/runs/{run}/frame").status_code == 200
            pointer = snapshot["frame"]["pointer"]
            assert pointer["sequence"] == 1
            assert 0 < pointer["x"] < 1 and 0 < pointer["y"] < 1


def test_snapshot_replace_recovers_from_temporary_windows_reader(tmp_path, monkeypatch):
    from qa_poc.schemas import Blackboard
    from qa_poc.storage import FileStore

    store = FileStore(tmp_path, Blackboard(run_id="test", mode="browser_scripted"))
    replace = Path.replace
    calls = []

    def busy_once(self, destination):
        calls.append(destination)
        if len(calls) == 1:
            error = PermissionError("sharing violation")
            error.winerror = 32
            raise error
        return replace(self, destination)

    monkeypatch.setattr(Path, "replace", busy_once)
    store.save()
    assert len(calls) == 2
    assert (store.folder / "shared_state.json").is_file()

def script_model(*actions):
    queue = iter(actions)
    def choose(payload):
        name, label, aliases = next(queue)
        ref = next((control["ref"] for control in payload["observation"]["controls"]
                    if control["label"] == label), "")
        assert not label or ref
        return {"action": name, "ref": ref, **aliases}
    return choose


def collect_reviewed_run(tmp_path, provider, request):
    cfg = config(tmp_path).model_copy(update={"llm_provider": "openai", "llm_model": "fixture",
                                             "llm_base_url": provider + "/v1"})
    with TestClient(create_app(cfg, tmp_path / "control")) as client:
        client.get("/browser-workspace")
        start = client.post("/api/browser/start", json=request)
        assert start.status_code == 200, start.text
        run = start.json()["run_id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            snapshot = client.get(f"/api/runs/{run}").json()
            if snapshot["status"] in {"COMPLETED", "INTERRUPTED"}:
                break
            time.sleep(.15)
        response = client.get(f"/api/runs/{run}/report")
        assert response.status_code == 200, snapshot
        data = response.json()
        for check in data["report"]["assertions"]:
            for ref in check["evidence_refs"]:
                assert client.get(f"/api/runs/{run}/artifacts/{ref}").status_code == 200
        return data["report"]


@pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires Chromium")
def test_dashboard_authentication_and_guest_isolation(tmp_path, monkeypatch):
    from test_phase_e_mock import model_server

    monkeypatch.setenv("QA_BROWSER_MEMBER_USER", "reader@example.test")
    monkeypatch.setenv("QA_BROWSER_MEMBER_PASSWORD", "demo-pass")
    choose = script_model(
        ("fill", "Email address", {"data_key": "username"}),
        ("fill", "Passphrase", {"data_key": "password"}),
        *(("click", "Continue", {}),) * 4,
        ("submit", "Continue", {}), ("wait", "", {}),
        ("click", "Session state", {}), ("check", "", {}),
    )
    with functional_site("studio") as (url, counts, _), model_server(choose) as provider:
        reviewed = plan(url, [step("member_login", "Studio dashboard ready", ["fill", "submit", "wait"],
                                   session="member", needs_login=True,
                                   gate={"field": "status_text", "match": "nonempty"}),
                              step("guest_state", "Signed out", ["click"],
                                   session="guest", depends_on=["member_login"])], sessions=["member", "guest"])
        report = collect_reviewed_run(tmp_path, provider, {
            "plan": reviewed.model_dump(mode="json"), "approved": True,
            "credentials": {"member": {"username": "QA_BROWSER_MEMBER_USER", "password": "QA_BROWSER_MEMBER_PASSWORD"}},
        })
        assert {c["rule_id"]: c["outcome"] for c in report["assertions"]} == {"member_login": "PASS", "guest_state": "PASS"}
        assert report["cleanup"]["browser_sessions"]["contexts_opened"] == 2
        assert report["cleanup"]["browser_sessions"]["server_session_revocation"] == "NOT_VERIFIED"
        assert counts["/login"] == 1
        assert "demo-pass" not in json.dumps(report)


@pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires Chromium and PostgreSQL")
def test_dashboard_full_stack_verification_and_cleanup(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from qa_poc.config import FixtureSettings
    from test_phase_d import application, source_bundle
    from test_phase_e_mock import model_server

    cfg = FixtureSettings()
    monkeypatch.setenv("QA_VERIFIER_PHASE_E", cfg.verifier_database_url.get_secret_value())
    engine = create_engine(cfg.test_database_url.get_secret_value(), connect_args={"connect_timeout": 5})
    root = tmp_path / "source"
    version = source_bundle(root, "dispatch")
    choose = script_model(
        ("click", "Service status", {}), ("check", "", {}), ("navigate", "", {}),
        ("click", "Open request", {}), ("fill", "Test reference", {"data_key": "marker"}),
        ("submit", "Save test request", {}), ("check", "", {}),
    )
    try:
        with application("dispatch", engine, version) as (url, profile, counts, unrelated, owned), model_server(choose) as provider:
            profile["database_url_env"] = "QA_VERIFIER_PHASE_E"
            profile["source"] = {"root": str(root), "version_path": "/version",
                                 "manifest_sha256": version["manifest_sha256"], "hints": {"service": "ui"}}
            reviewed = plan(url, [step("service", "Service is available", ["click"]),
                                  step("created", "Request saved", ["navigate", "click", "fill", "submit"])])
            report = collect_reviewed_run(tmp_path, provider, {"plan": reviewed.model_dump(mode="json"), "approved": True,
                                                               "verification": profile})
            checks = {c["rule_id"]: c["outcome"] for c in report["assertions"]}
            assert [checks[c] for c in ("service", "created", "api_value", "db_value", "missing_field")] == [
                "FAIL", "PASS", "PASS", "PASS", "INCONCLUSIVE"]
            assert report["source_verified"] and report["cleanup"]["application_data"]["removal_verified"]
            assert counts == {"post": 1, "delete": 1} and unrelated() is not None and owned() is None
    finally:
        engine.dispose()
