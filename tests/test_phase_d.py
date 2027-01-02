import hashlib
import json
import os
from collections import Counter
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from phase_c_sites import functional_site
from qa_poc.browser_actions import FunctionalBrowser, UncertainSubmission
from qa_poc.browser_workflow import run_reviewed_workflow
from qa_poc.config import FixtureSettings
from qa_poc.deep_contracts import ApiCheck, VerificationProfile
from qa_poc.evaluators import EvidenceUnavailable, matches, value_at
from qa_poc.source_verification import SourceVerifier
from test_phase_c import Script, action, config, plan, step

CATALOG_BANNER = "Catalog is paused"
DISPATCH_BANNER = "Dispatch review delayed"
integration = pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires Chromium and local PostgreSQL")


def test_checks_use_typed_values_and_confined_paths():
    assert matches({"count": [1]}, {"count": [1]}, "equals")
    assert not matches({"count": [1]}, {"count": [True]}, "equals")
    assert value_at({"items": [{"title": "Book"}]}, ["items", 0, "title"]) == "Book"
    with pytest.raises(EvidenceUnavailable):
        value_at({"items": []}, ["items", 0])
    for path in ("//example.test/record", "/a/../record", "/a%2Fb", "/a?b=c"):
        with pytest.raises(ValueError):
            ApiCheck(id="path", path=path, expected=0)


def source_bundle(root, kind):
    root.mkdir()
    raw = Path(__file__).read_bytes()
    (root / "fixture.py").write_bytes(raw)
    document = {"version": f"{kind}-fixture-1", "files": {"ui": {
        "path": "fixture.py", "sha256": hashlib.sha256(raw).hexdigest(),
        "literal": ("CATALOG_" if kind == "catalog" else "DISPATCH_") + "BANNER = "}}}
    manifest = root / "source-manifest.json"
    manifest.write_text(json.dumps(document), encoding="utf-8")
    digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    return {"version": document["version"], "manifest_sha256": digest}


def test_source_binding_rejects_version_mismatch_and_changed_file(tmp_path):
    from qa_poc.deep_contracts import SourceProfile
    root = tmp_path / "matched"
    deployment = source_bundle(root, "catalog")
    profile = SourceProfile(root=str(root), version_path="/version",
                            manifest_sha256=deployment["manifest_sha256"], hints={"status": "ui"})
    with pytest.raises(EvidenceUnavailable, match="Deployment version"):
        SourceVerifier(profile, lambda _: (200, {**deployment, "version": "another"})).verify()
    (root / "fixture.py").write_text("Changed", encoding="utf-8")
    with pytest.raises(EvidenceUnavailable, match="has changed"):
        SourceVerifier(profile, lambda _: (200, deployment)).inspect("status", None, None)


@contextmanager
def application(kind, engine, deployment, *, receipt=False, drop_write=False, status_page=None):
    catalog = kind == "catalog"
    table = "phase_d_" + uuid4().hex[:12]
    id_column = "copy_id" if catalog else "ticket"
    data_column = "copies" if catalog else "region"
    id_type = "INTEGER" if catalog else "VARCHAR(40)"
    value_type = "INTEGER" if catalog else "VARCHAR(40)"
    identifier = 12 if catalog else "box-A3"
    sentinel = 10 if catalog else "box-A1"
    expected = 4 if catalog else "north"
    post_path = "/catalog/reserve" if catalog else "/dispatch/jobs"
    list_path = "/catalog/find" if catalog else "/dispatch/query"
    item_path = "/catalog/entries" if catalog else "/dispatch/tickets"
    owner_field, id_field = ("run", "id") if catalog else ("batch", "ticket")
    value_path = ["hold", "count"] if catalog else ["route", "region"]
    counts = Counter()

    def row(key):
        with engine.connect() as db:
            return db.execute(text(f'SELECT "{id_column}", marker, "{data_column}" FROM "{table}" '
                                   f'WHERE "{id_column}"=:key'), {"key": key}).first()

    def body(item):
        key, marker, value = item
        result = {id_field: key, owner_field: marker}
        result.update({"hold": {"count": value}} if catalog else {"route": {"region": value}})
        return result

    def insert(db, key, marker):
        db.execute(text(f'INSERT INTO "{table}" VALUES (:key, :marker, :value)'),
                   {"key": key, "marker": marker, "value": expected})

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, value="", etag=None):
            is_json = not isinstance(value, str)
            payload = (json.dumps(value) if is_json else value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json" if is_json else "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            if etag:
                self.send_header("ETag", etag)
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            url = urlsplit(self.path)
            path = url.path
            if path == "/":
                self.reply(200, '<a href="/status">Service status</a> <a href="/create">Open request</a>')
            elif receipt and path == "/receipt":
                self.reply(200, f"Request saved: {identifier}" if row(identifier) else "Request missing")
            elif path == "/status":
                self.reply(200, status_page if status_page is not None else CATALOG_BANNER if catalog else DISPATCH_BANNER)
            elif path == "/create":
                tag = '<label>Test reference<input name="marker"></label>' if catalog else '<label for="rid">Test reference</label><input id="rid" name="marker">'
                self.reply(200, f'<form method="post" action="{post_path}">{tag}<button>Save test request</button></form>')
            elif path == "/version":
                self.reply(200, deployment)
            elif path == "/openapi":
                self.reply(200, {"paths": {item_path + "/{id}": {"get": {}}}})
            elif path == list_path:
                # Include an unrelated row to exercise client-side ownership filtering.
                marker = parse_qs(url.query)["reference"][0]
                owned = [row(sentinel)]
                candidate = row(identifier)
                if candidate is not None and candidate[1] == marker:
                    owned.append(candidate)
                values = [body(item) for item in owned]
                self.reply(200, values if catalog else {"tickets": values})
            elif path.startswith(item_path + "/"):
                key = path.removeprefix(item_path + "/")
                current = row(int(key) if catalog else key)
                self.reply(200, body(current), etag='"fixture-version-1"') if current else self.reply(404)
            else:
                self.reply(404)

        def do_POST(self):
            counts["post"] += 1
            if self.path != post_path:
                self.reply(404)
                return
            marker = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())["marker"][0]
            if not drop_write:
                with engine.begin() as db:
                    insert(db, identifier, marker)
            if receipt:
                self.reply(200, f'<p>Request saved: {identifier}</p><a href="/receipt">View receipt</a>')
                return
            self.reply(200, "<p>Request saved</p>")

        def do_DELETE(self):
            counts["delete"] += 1
            if self.path != f"{item_path}/{identifier}" or self.headers.get("If-Match") != '"fixture-version-1"':
                self.reply(412)
                return
            with engine.begin() as db:
                db.execute(text(f'DELETE FROM "{table}" WHERE "{id_column}"=:key'), {"key": identifier})
            self.reply(204)

    with engine.begin() as db:
        db.execute(text(f'CREATE TABLE "{table}" ("{id_column}" {id_type} PRIMARY KEY, '
                        f'marker VARCHAR(80), "{data_column}" {value_type})'))
        insert(db, sentinel, "unrelated")
    try:
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                profile = {"openapi_path": "/openapi", "database_url_env": "PHASE_D_VERIFIER",
                           "replay_failures": True, "resources": {
                               "submit_path": post_path, "marker_alias": "marker", "lookup_path": list_path,
                               "lookup_parameter": "reference", "items": [] if catalog else ["tickets"],
                               "id_field": id_field, "owner_field": owner_field, "item_path": item_path + "/{id}", "remove": True},
                           "checks": [
                               {"id": "api_value", "layer": "api", "path": item_path + "/{id}", "item": True,
                                "field": value_path, "expected": expected, "depends_on": ["created"]},
                               {"id": "db_value", "layer": "database", "table": table, "key_column": id_column,
                                "column": data_column, "expected": expected, "depends_on": ["api_value"]},
                               {"id": "api_mismatch", "layer": "api", "path": item_path + "/{id}", "item": True,
                                "field": value_path, "expected": "unexpected", "depends_on": ["created"]},
                               {"id": "db_mismatch", "layer": "database", "table": table, "key_column": id_column,
                                "column": data_column, "expected": "unexpected", "depends_on": ["created"]},
                               {"id": "missing_field", "layer": "api", "path": item_path + "/{id}", "item": True,
                                "field": ["absent"], "expected": expected, "depends_on": ["created"]},
                           ]}
                yield f"http://127.0.0.1:{server.server_port}", profile, counts, lambda: row(sentinel), lambda: row(identifier)
            finally:
                server.shutdown()
                thread.join(timeout=5)
    finally:
        with engine.begin() as db:
            db.execute(text(f'DROP TABLE "{table}"'))


@integration
@pytest.mark.parametrize("kind", ["catalog", "dispatch"])
def test_independent_api_db_source_replay_and_cleanup(tmp_path, monkeypatch, kind):
    settings = FixtureSettings()
    monkeypatch.setenv("PHASE_D_VERIFIER", settings.verifier_database_url.get_secret_value())
    engine = create_engine(settings.test_database_url.get_secret_value())
    verifier = create_engine(settings.verifier_database_url.get_secret_value())
    root = tmp_path / "source"
    version = source_bundle(root, kind)
    try:
        with application(kind, engine, version, receipt=True) as (url, profile, counts, unrelated, owned):
            profile["source"] = {"root": str(root), "version_path": "/version",
                                 "manifest_sha256": version["manifest_sha256"], "hints": {"service": "ui"}}
            api_check, db_check, *_ = profile["checks"]
            expected_id = 12 if kind == "catalog" else "box-A3"
            profile["checks"].extend([
                {**api_check, "id": "api_id", "field": [profile["resources"]["id_field"]], "expected": expected_id},
                {**db_check, "id": "db_id", "column": db_check["key_column"], "expected": expected_id,
                 "depends_on": ["api_id"]},
            ])
            workflow = plan(url, [
                step("service", "Service is available", ["click"]),
                step("created", "Request saved", ["navigate", "click", "fill", "submit"]),
            ])
            actions = Script([action("click", "Service status"), action("check"), action("navigate"),
                              action("click", "Open request"), action("fill", "Test reference", data_key="marker"),
                              action("submit", "Save test request"), action("check")])
            report, folder = run_reviewed_workflow(config(tmp_path), workflow, chooser=actions,
                                                    verification=VerificationProfile.model_validate(profile))
            checks = {check["rule_id"]: check for check in report["assertions"]}
            assert [checks[id]["outcome"] for id in ("service", "created", "api_value", "db_value", "missing_field")] == [
                "FAIL", "PASS", "PASS", "PASS", "INCONCLUSIVE"]
            assert checks["api_mismatch"]["outcome"] == checks["db_mismatch"]["outcome"] == "FAIL"
            findings = {issue["rule_id"]: issue["diagnosis"] for issue in report["bug_candidates"]}
            assert all(findings[id]["replay"][0]["outcome"] == "REPRODUCED" for id in ("api_mismatch", "db_mismatch"))
            diagnosis = findings["service"]
            assert diagnosis["replay"][0]["outcome"] == "REPRODUCED"
            assert diagnosis["source"]["version"] == version["version"]
            assert report["source_verified"]
            matched = [finding for finding in report["bug_candidates"] if finding["root_cause_status"] == "LIKELY"]
            assert matched and all(finding["evidence_level"] == "LIKELY_SOURCE_LOCATION"
                                   and finding["independent_cause"] == "NOT_ESTABLISHED" for finding in matched)
            assert (folder / "replay_actions.jsonl").is_file()
            ledger = json.loads((folder / "resource_tracking.json").read_text())
            assert ledger["authorized_business_attempts"] == 1 and len(ledger["owned_ids"]) == 1
            entity_id, = ledger["owned_ids"]
            assert f"Request saved: {entity_id}" in checks["created"]["actual"]
            assert checks["api_id"]["actual"]["value"] == checks["db_id"]["actual"] == expected_id
            for rule in ("api_value", "db_value", "api_id", "db_id"):
                evidence = json.loads((folder / checks[rule]["evidence_refs"][0]).read_text())
                assert evidence["run_owned_id"] == entity_id
            reservations = [json.loads(line) for line in (folder / "action_reservations.jsonl").read_text().splitlines()]
            assert reservations
            for acquired, released in zip(reservations[::2], reservations[1::2], strict=True):
                assert acquired["state"] == "reserved" and released["state"] == "released"
                assert acquired["action_id"] == released["action_id"]
            shared = json.loads((folder / "shared_state.json").read_text())
            assert shared["reservations"] == {} and shared["run_owned_ids"] == [entity_id]
            decisions = [json.loads(line) for line in (folder / "specialist_decisions.jsonl").read_text().splitlines()]
            assert all(row["source"] == "deterministic" for row in decisions if row["check_id"] in {"api_value", "db_value"})
            assert report["cleanup"]["application_data"]["outcome"] == "REMOVED"
            assert counts == {"post": 1, "delete": 1}
            assert unrelated() is not None and owned() is None
            with verifier.connect() as conn, pytest.raises(SQLAlchemyError):
                table = profile["checks"][1]["table"]
                conn.execute(text(f'DELETE FROM "{table}" WHERE false'))
        with application(kind, engine, {}, status_page="<h1>Service is available</h1>") as reset:
            reset_url, _, reset_counts, unrelated, owned = reset
            assert unrelated() is not None and owned() is None
            targeted = plan(reset_url, [step("service", "Service is available", ["click"])])
            result, _ = run_reviewed_workflow(config(tmp_path), targeted,
                chooser=Script([action("click", "Service status"), action("check")]))
            assert result["assertions"][0]["outcome"] == "PASS" and not reset_counts
    finally:
        engine.dispose()
        verifier.dispose()


@integration
def test_uncertain_business_submission_is_reconciled_without_repeating_post(tmp_path, monkeypatch):
    original = FunctionalBrowser._submit

    def lose_confirmation(self, element, timeout):
        original(self, element, timeout)
        raise UncertainSubmission("Fixture lost a response after commit")

    monkeypatch.setattr(FunctionalBrowser, "_submit", lose_confirmation)
    engine = create_engine(FixtureSettings().test_database_url.get_secret_value())
    try:
        with application("catalog", engine, {}) as (url, profile, counts, unrelated, owned):
            workflow = plan(url, [step("created", "Request saved", ["click", "fill", "submit"])])
            actions = Script([action("click", "Open request"), action("fill", "Test reference", data_key="marker"),
                              action("submit", "Save test request")])
            report, folder = run_reviewed_workflow(config(tmp_path), workflow, chooser=actions,
                verification=VerificationProfile.model_validate({"resources": profile["resources"]}))
            assert report["assertions"][0]["outcome"] == "INCONCLUSIVE"
            assert report["cleanup"]["application_data"]["removal_verified"]
            assert counts == {"post": 1, "delete": 1}
            assert unrelated() is not None and owned() is None
            assert json.loads((folder / "shared_state.json").read_text())["reservations"] == {}
            events = [json.loads(line) for line in (folder / "action_reservations.jsonl").read_text().splitlines()]
            assert [event["state"] for event in events[-2:]] == ["reserved", "released"]
            assert events[-2]["action_id"] == events[-1]["action_id"]
    finally:
        engine.dispose()


@integration
def test_replay_on_third_application(tmp_path):
    with functional_site("library", reservation_heading="Reservation unavailable") as (url, counts, _):
        reviewed = plan(url, [step("opening", "Book reservation", ["click"])])
        actions = Script([action("click", "Reserve a book"), action("check")])
        report, _ = run_reviewed_workflow(config(tmp_path), reviewed, chooser=actions,
                                        verification=VerificationProfile(replay_failures=True))
        assert report["bug_candidates"][0]["diagnosis"]["replay"][0]["outcome"] == "REPRODUCED"
        assert report["bug_candidates"][0]["root_cause_status"] == "UNCONFIRMED"
        assert not counts

@integration
def test_replay_never_repeats_a_committed_form(tmp_path):
    with functional_site("library") as (url, counts, _):
        workflow = plan(url, [step("reservation", "Reservation queued", ["click", "fill", "submit"])],
                        data={"reader": "Demo"})
        actions = Script([action("click", "Reserve a book"), action("fill", "Reader name", data_key="reader"),
                          action("submit", "Confirm reservation"), action("check")])
        report, _ = run_reviewed_workflow(config(tmp_path), workflow, chooser=actions,
                                        verification=VerificationProfile(replay_failures=True))
        assert report["assertions"][0]["outcome"] == "FAIL"
        assert report["bug_candidates"][0]["diagnosis"]["replay"][0]["outcome"] == "INCONCLUSIVE"
        assert counts["/reserve"] == 1

@integration
@pytest.mark.parametrize("lost", [False, True], ids=["clean", "lost-write"])
def test_dispatch_receipt_persistence_and_independent_replay(tmp_path, monkeypatch, lost):
    cfg = FixtureSettings()
    monkeypatch.setenv("PHASE_D_VERIFIER", cfg.verifier_database_url.get_secret_value())
    engine = create_engine(cfg.test_database_url.get_secret_value())
    signatures = []
    try:
        # Each attempt starts a separate deployment with a new table, session and run marker.
        for attempt in range(2):
            with application("dispatch", engine, {}, receipt=True, drop_write=lost) as site:
                url, profile, counts, unrelated, owned = site
                profile.pop("openapi_path")
                profile["checks"] = [
                    {"id": "api_receipt", "layer": "api", "path": "/dispatch/tickets/box-A3",
                     "status_only": True, "status": 200, "expected": 200, "depends_on": ["saved"]},
                    {"id": "db_receipt", "layer": "database", "table": profile["checks"][1]["table"],
                     "row_count": True, "run_marker": True, "key_column": "marker", "expected": "one",
                     "depends_on": ["saved"]},
                ]
                workflow = plan(url, [
                    step("saved", "Request saved: box-A3", ["click", "fill", "submit"]),
                    step("reloaded", "Request saved: box-A3", ["click", "reload"], depends_on=["saved"]),
                ], data={"marker": "sample"})
                actions = Script([action("click", "Open request"), action("fill", "Test reference", data_key="marker"),
                                  action("submit", "Save test request"), action("check"),
                                  action("click", "View receipt"), action("reload"), action("check")])
                report, _ = run_reviewed_workflow(config(tmp_path / str(attempt)), workflow, chooser=actions,
                                                   verification=VerificationProfile.model_validate(profile))
                checks = {a["rule_id"]: a for a in report["assertions"]}
                assert checks["saved"]["outcome"] == "PASS"
                ids = ("reloaded", "api_receipt", "db_receipt")
                assert all(checks[key]["outcome"] == ("FAIL" if lost else "PASS") for key in ids)
                signatures.append([checks[key]["actual"] for key in ids])
                if lost:
                    repeats = {bug["rule_id"]: bug["diagnosis"]["replay"][0]["outcome"]
                               for bug in report["bug_candidates"] if bug["rule_id"] in ids[1:]}
                    assert repeats == dict.fromkeys(ids[1:], "REPRODUCED")
                    # No discovered owned key means no authorized delete.
                    assert report["cleanup"]["outcome"] == "INCONCLUSIVE"
                else:
                    assert report["cleanup"]["outcome"] == "PASS"
                assert counts["post"] == 1 and counts["delete"] == int(not lost)
                assert unrelated() and not owned()
        assert signatures[0] == signatures[1]
    finally:
        engine.dispose()
