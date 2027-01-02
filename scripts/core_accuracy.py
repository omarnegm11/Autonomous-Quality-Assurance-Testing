"""Score matched functional faults against isolated local builds using the fixed strategy."""
import argparse
from contextlib import closing, contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from html import escape
import json
import os
from pathlib import Path
import sqlite3
from threading import Thread

from qa_poc.browser_workflow import run_reviewed_workflow
from qa_poc.config import ModelBrowserSettings
from qa_poc.deep_contracts import VerificationProfile
from qa_poc.experiments import FixedAction, FixedChooser, write
from qa_poc.schemas import now
from qa_poc.workflow_contracts import ReviewedWorkflow


MEMBER = "qa-fixture-member"
TOKEN_ENV = "QA_VERIFIER_CORE_ACCURACY_TOKEN"
CASES = {
    "catalog_ui": {"setting": "heading", "clean": "Catalog ready", "fault": "Catalog delayed", "rule": "heading"},
    "inventory_api": {"setting": "inventory", "clean": 6, "fault": 0, "rule": "quantity"},
    "dispatch_persistence": {"setting": "persist", "clean": True, "fault": False, "rule": "receipt"},
    "member_authorization": {"setting": "member_enabled", "clean": True, "fault": False, "rule": "member_access"},
}


@contextmanager
def fixture(root, case, deployment):
    settings = json.loads((root / "build.json").read_text(encoding="utf-8"))
    database = root / "records.sqlite3"
    if case == "dispatch_persistence":
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE receipts (id INTEGER PRIMARY KEY)")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, body):
            media = "text/html" if isinstance(body, str) else "application/json"
            content = (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(status)
            self.send_header("Content-Type", media + "; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            if self.path == "/version":
                return self.reply(200, deployment)
            if self.path == "/" and case == "catalog_ui":
                return self.reply(200, f"<!doctype html><h1>{escape(settings['heading'])}</h1>")
            if self.path == "/" and case == "dispatch_persistence":
                return self.reply(200, '<!doctype html><form method="post" action="/save">'
                                       '<button type="submit">Save dispatch</button></form>')
            if self.path == "/":
                return self.reply(200, "<!doctype html><h1>Fixture ready</h1>")
            if self.path == "/api/quantity" and case == "inventory_api":
                return self.reply(200, {"available": settings["inventory"]})
            if self.path == "/api/member" and case == "member_authorization":
                member_allowed = self.headers.get("Authorization") == f"Bearer {MEMBER}" and settings["member_enabled"]
                return self.reply(200 if member_allowed else 403, {})
            if self.path in {"/receipt", "/api/receipt"} and case == "dispatch_persistence":
                with closing(sqlite3.connect(database)) as db:
                    present = db.execute("SELECT id FROM receipts WHERE id = 17").fetchone() is not None
                if self.path == "/api/receipt":
                    return self.reply(200, {"id": 17}) if present else self.reply(404, {})
                return self.reply(200, "<!doctype html><h1>Dispatch saved: 17</h1>" if present else
                                  "<!doctype html><h1>Dispatch missing</h1>")
            return self.reply(404, {})

        def do_POST(self):
            if self.path != "/save" or case != "dispatch_persistence":
                return self.reply(404, {})
            if settings["persist"]:
                with closing(sqlite3.connect(database)) as db, db:
                    db.execute("INSERT INTO receipts VALUES (17)")
            return self.reply(200, '<!doctype html><h1>Dispatch saved: 17</h1><a href="/receipt">View dispatch</a>')

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/"
        finally:
            server.shutdown()
            thread.join()


def review(case, url, root, digest):
    rule = CASES[case]["rule"]
    description = "Verify the reviewed build behavior"
    checks = []
    allow_submit = case == "dispatch_persistence"
    if allow_submit:
        value = "Dispatch saved: 17"
        steps = [
            {"id": "saved", "goal": "Save a dispatch", "expected": value, "actions": ["submit", "check"],
             "readiness": {"after_action": "submit", "after_control": {"name": "Save dispatch"},
                           "conditions": [{"kind": "location", "path": "/save"}]}},
            {"id": rule, "goal": "Verify dispatch 17 after reloading its receipt", "expected": value,
             "text_region": "h1", "match": "equals", "actions": ["click", "reload", "check"], "depends_on": ["saved"],
             "readiness": {"after_action": "reload", "conditions": [{"kind": "location", "path": "/receipt"}],
                           "prerequisites": [{"action": "click", "control": {"name": "View dispatch"}}]}},
        ]
        actions = [("saved", "submit", "Save dispatch"), (rule, "click", "View dispatch"), (rule, "reload", "")]
        checks = [{"layer": "api", "id": "record", "path": "/api/receipt", "field": ["id"],
                   "expected": 17, "depends_on": ["saved"]}]
    else:
        heading_id = rule if case == "catalog_ui" else "fixture_ready"
        value = "Catalog ready" if case == "catalog_ui" else "Fixture ready"
        steps = [{"id": heading_id, "goal": "Check the fixture heading", "expected": value,
                  "text_region": "h1", "match": "equals", "actions": ["check"]}]
        actions = [(heading_id, "check", "")]
        if case == "inventory_api":
            checks = [{"layer": "api", "id": rule, "path": "/api/quantity", "field": ["available"], "expected": 6}]
        elif case == "member_authorization":
            checks = [{"layer": "api", "id": rule, "path": "/api/member", "status_only": True, "expected": 200}]

    plan = ReviewedWorkflow.model_validate({"request": {"target": {"url": url},
        "allow_submit": allow_submit, "retain_fixture_data": allow_submit,
        "objective": {"description": description, "expected_outcomes": [description]}},
        "steps": steps, "requirements": [{"id": "build_behavior", "outcome_index": 0,
                                            "check_ids": [item["id"] for item in [*steps, *checks]]}]})
    verification = VerificationProfile.model_validate({"checks": checks, "replay_failures": True,
        "api_token_env": TOKEN_ENV if case == "member_authorization" else None,
        "source": {"root": str(root), "version_path": "/version", "manifest_sha256": digest, "hints": {rule: "setting"}}})
    return plan, verification, FixedChooser(FixedAction(step=step, action=action, label=label)
                                            for step, action, label in actions)


def score(report, signatures, revision, line):
    checks = {row["rule_id"]: row for row in report["assertions"]}
    assertions = {rule: row["outcome"] for rule, row in checks.items()}
    findings = {row["rule_id"]: row for row in report["bug_candidates"]}
    detected = {rule for rule, actual in signatures.items() if rule in findings and assertions.get(rule) == "FAIL"
                and checks[rule]["actual"] == actual}
    located = {rule: (row["diagnosis"].get("source") or {}) for rule, row in findings.items()}
    locations = {rule for rule, source in located.items() if source}
    correct_location = {rule for rule in detected if report.get("source_verified")
                        and report.get("app_version") == revision and located.get(rule, {}).get("file") == "build.json"
                        and located[rule].get("version") == revision and located[rule].get("line") == line}
    replay_outcomes = {rule: findings[rule]["reproduction_outcome"] for rule in detected}
    return {"verdicts": assertions, "labeled_faults": len(signatures), "detected_faults": len(detected),
            "correct_locations": len(correct_location), "incorrect_locations": len(locations - correct_location),
            "replays_confirmed": list(replay_outcomes.values()).count("REPRODUCED"),
            "replay_outcomes": replay_outcomes,
            "false_reports": len(findings.keys() - detected), "conclusive_checks": sum(
                outcome in {"PASS", "FAIL"} for outcome in assertions.values()), "scheduled_checks": len(assertions),
            "verified_workflow": bool(assertions) and signatures.keys() == detected and all(
                outcome == ("FAIL" if rule in signatures else "PASS") for rule, outcome in assertions.items()),
            "uncertainty": {rule: row["diagnosis"].get("uncertainty", "Cause remains unconfirmed.")
                            for rule, row in findings.items()}}


def run_trial(cfg, output, case, variant, repetition):
    definition = CASES[case]
    revision = f"{case}-{variant}-v1"
    root = output / f"{revision}-{repetition}"
    root.mkdir()
    setting = definition["setting"]
    value = definition["fault" if variant == "fault" else "clean"]
    source = json.dumps({"application": case, setting: value}, indent=2) + "\n"
    (root / "build.json").write_bytes(source.encode())
    literal = json.dumps(setting)
    line = next(index for index, text in enumerate(source.splitlines(), 1) if literal in text)
    manifest = {"version": revision, "files": {"setting": {"path": "build.json",
        "sha256": sha256(source.encode()).hexdigest(), "literal": literal}}}
    encoded = json.dumps(manifest).encode()
    (root / "source-manifest.json").write_bytes(encoded)
    digest = sha256(encoded).hexdigest()
    deployment = {"version": revision, "manifest_sha256": digest}
    with fixture(root, case, deployment) as url:
        plan, verification, chooser = review(case, url, root, digest)
        report, folder = run_reviewed_workflow(cfg, plan, verification=verification, chooser=chooser,
                                               selection_label="browser_fixed")
    signatures = {
        "catalog_ui": {"heading": "Catalog delayed"},
        "inventory_api": {"quantity": {"status": 200, "value": 0}},
        "dispatch_persistence": {"receipt": "Dispatch missing", "record": {"status": 404}},
        "member_authorization": {"member_access": {"status": 403}},
    }[case] if variant == "fault" else {}
    result = score(report, signatures, revision, line)
    if case == "dispatch_persistence":
        with closing(sqlite3.connect(f"{(root / 'records.sqlite3').as_uri()}?mode=ro", uri=True)) as db:
            present = db.execute("SELECT id FROM receipts WHERE id = 17").fetchone() is not None
        result["sqlite_receipt_present"] = present
        result["verified_workflow"] &= present == (variant != "fault")
    return {"case": case, "build": revision, "variant": variant, "repetition": repetition,
            "location_labels": int(variant == "fault"),
            "expected_failures": signatures, "report": str(folder / "report.json"), **result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--repeat", type=int, default=2)
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    output = args.output.resolve()
    output.mkdir(parents=True)
    os.environ[TOKEN_ENV] = MEMBER
    cfg = ModelBrowserSettings(_env_file=None, runs_dir=output / "runs", max_actions=18, max_seconds=45)
    summary = {"started": now(), "strategy": "fixed", "trials": []}
    for case in CASES:
        for repetition in range(1, args.repeat + 1):
            for variant in ("clean", "fault", "restored"):
                result = run_trial(cfg, output, case, variant, repetition)
                summary["trials"].append(result)
                write(output / "results.json", summary)
    metrics = ("labeled_faults", "detected_faults", "location_labels", "correct_locations", "incorrect_locations", "replays_confirmed",
               "false_reports", "conclusive_checks", "scheduled_checks", "verified_workflow")
    summary["builds"] = {}
    for row in summary["trials"]:
        build = summary["builds"].setdefault(row["build"], dict.fromkeys(metrics, 0))
        for metric in metrics:
            build[metric] += row[metric]
    write(output / "results.json", summary)
    if not all(row["verified_workflow"] and not row["false_reports"] and not row["incorrect_locations"]
               and row["correct_locations"] == row["location_labels"] for row in summary["trials"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
