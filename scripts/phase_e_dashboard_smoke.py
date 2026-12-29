"""Development dashboard smoke against local Studio and booking fixtures with the configured real provider."""
import argparse
import json
import os
from pathlib import Path
import sys
import time

from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from qa_poc.browser_workflow import retry_settings
from qa_poc.config import ModelBrowserSettings, FixtureSettings, model_api_key
from qa_poc.dashboard import create_app

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from phase_c_sites import functional_site
from phase_e_sites import DAY, booking
from test_phase_c import plan, step


def exercise(cfg, control, reviewed, **extras):
    with TestClient(create_app(cfg, control)) as client:
        assert client.get("/browser-workspace").status_code == 200
        response = client.post("/api/browser/start", json={
            "approved": True, "plan": reviewed.model_dump(mode="json"), **extras})
        assert response.status_code == 200, response.status_code
        run = response.json()["run_id"]
        deadline = time.monotonic() + cfg.max_seconds + 30
        while time.monotonic() < deadline:
            if client.get(f"/api/runs/{run}").json()["status"] in {"COMPLETED", "INTERRUPTED"}:
                break
            time.sleep(1)
        response = client.get(f"/api/runs/{run}/report")
        assert response.status_code == 200, response.status_code
        report = response.json()["report"]
        for item in report["assertions"]:
            for ref in item["evidence_refs"]:
                assert client.get(f"/api/runs/{run}/artifacts/{ref}").status_code == 200
        print(control.name, run, report["llm_execution"],
              {a["rule_id"]: a["outcome"] for a in report["assertions"]},
              report["cleanup"].get("browser_sessions"), report["cleanup"].get("application_data"), flush=True)
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True)
    cfg = ModelBrowserSettings(runs_dir=root / "runs")
    if not model_api_key(cfg):
        raise ValueError("Configure the local model credential first")
    print(json.dumps({**retry_settings(cfg), "max_actions": cfg.max_actions}), flush=True)
    os.environ["QA_BROWSER_SMOKE_MEMBER"] = "reader@example.test"
    os.environ["QA_BROWSER_SMOKE_PASSWORD"] = "demo-pass"
    with functional_site("studio") as (url, counts, _):
        reviewed = plan(url, [
            step("member_login", "Studio dashboard ready", ["fill", "submit", "wait"], session="member",
                 needs_login=True, gate={"field": "status_text", "match": "nonempty"}),
            step("guest_state", "Signed out", ["click", "wait"], session="guest", depends_on=["member_login"],
                 gate={"field": "path", "value": "/session"})], sessions=["member", "guest"])
        reviewed.steps[0].goal = "Sign in as the member and verify the dashboard is ready"
        reviewed.steps[1].goal = "In the isolated guest session, open Session state and verify signed-out state"
        studio = exercise(cfg, root / "studio", reviewed, credentials={
            "member": {"username": "QA_BROWSER_SMOKE_MEMBER", "password": "QA_BROWSER_SMOKE_PASSWORD"}})
        print("Studio login requests:", counts["/login"], flush=True)
    db_cfg = FixtureSettings()
    os.environ["QA_VERIFIER_PHASE_E"] = db_cfg.verifier_database_url.get_secret_value()
    db = create_engine(db_cfg.test_database_url.get_secret_value(), connect_args={"connect_timeout": 5})
    try:
        with booking(db) as (url, profile, read):
            reviewed = plan(url, [
                step("availability", "Slots available", ["click", "wait"], gate={"field": "status_text", "match": "nonempty"}),
                step("review", f"Review booking for {DAY}", ["fill", "submit", "wait"], depends_on=["availability"],
                     gate={"field": "path", "value": "/review"}),
                step("booked", f"Booking confirmed: {DAY}", ["submit", "wait"], depends_on=["review"],
                     gate={"field": "path", "value": "/reserve"})], data={"marker": "synthetic-reference"})
            reviewed.steps[0].goal = "Check availability for the date already shown"
            reviewed.steps[1].goal = "Fill Test reference from the marker alias and open the booking review"
            reviewed.steps[2].goal = "Place the reviewed synthetic booking and verify confirmation"
            result = exercise(cfg, root / "booking", reviewed, verification=profile)
            owned_absent = not read(result["run_id"])
            unrelated_preserved = bool(read("unrelated"))
            print("Booking oracle:", {"owned_absent": owned_absent, "unrelated_preserved": unrelated_preserved}, flush=True)
    finally:
        db.dispose()
    if (any(a["outcome"] != "PASS" for report in (studio, result) for a in report["assertions"])
            or not result["cleanup"]["application_data"]["removal_verified"] or not owned_absent or not unrelated_preserved):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
