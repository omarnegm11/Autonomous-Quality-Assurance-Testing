import json
import os
import shutil
import socket
import time
from collections import Counter
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import pytest
import httpx
from playwright.sync_api import Error as BrowserError

from qa_poc import browser_workflow
from qa_poc.api_contract import normalize_schema, ApiEvidenceUnavailable
from qa_poc.browser_actions import FunctionalBrowser
from qa_poc.browser_workflow import run_reviewed_workflow
from qa_poc.deep_contracts import VerificationProfile
from qa_poc.deep_verification import ApiEvidenceChoice, Support
from qa_poc.experiments import rescore_observations
from test_phase_c import Script, action, config, plan, step


browser_required = pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires Chromium")
JSON = "application/json"
VENDOR_JSON = "application/vnd.dispatch+json"
COOKIE = "fixture-member-session-value"
OBJECT = {"type": "object", "required": ["count"], "properties": {"count": {"type": "integer"}}}
ARRAY = {"type": "array", "items": {"type": "object", "required": ["route", "ready"], "properties": {
    "route": {"type": "string"}, "ready": {"type": "boolean"}}}}


@contextmanager
def site():
    replies = {
        "/catalog": (200, JSON, b'{"count":4,"unreviewed_secret":"not-evidence"}', {"$ref": "#/components/schemas/Count"}),
        "/dispatch": (200, VENDOR_JSON + "; charset=utf-8", b'[{"route":"north","ready":true}]', ARRAY),
        "/bad-json": (200, JSON, b'{"count":', OBJECT),
        "/null": (200, JSON, b"null", OBJECT),
        "/missing": (200, JSON, b"{}", OBJECT),
        "/wrong": (200, JSON, b'{"count":true}', OBJECT),
        "/empty": (204, "", b"", None),
        "/empty-json": (200, JSON, b"", OBJECT),
        "/media": (200, "text/plain", b'{"count":3}', OBJECT),
        "/wrong-status": (503, JSON, b'{"count":3}', OBJECT),
        "/schema-secret-field": (200, JSON, b'{"access_token":"never-store-this-value"}',
                                 {"type": "object", "required": ["access_token"],
                                  "properties": {"access_token": {"type": "string"}}}),
        "/unsupported": (200, JSON, b"{}", {"type": "object", "oneOf": []}),
        "/transport": (200, JSON, b"", OBJECT),
        "/public": (200, JSON, b'{"status":"up"}', None),
        "/private": (200, JSON, b'{"status":"member"}', None),
        "/left": (200, JSON, b"{}", None),
        "/right": (200, JSON, b"{}", None),
    }
    paths = {}
    counts, seen_cookies = Counter(), {}
    for path, (status, media, _, schema) in replies.items():
        response = {"description": "fixture outcome"}
        if schema is not None:
            documented_media = media.partition(";")[0] if path != "/media" else JSON
            response["content"] = {documented_media: {"schema": schema}}
        paths[path] = {"get": {"responses": {"200" if path == "/wrong-status" else str(status): response}}}
    document = {"openapi": "3.0.3", "paths": paths, "components": {"schemas": {"Count": OBJECT}}}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, status, media, body, headers=()):
            self.send_response(status)
            if media:
                self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(body)))
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            counts[self.path] += 1
            seen_cookies.setdefault(self.path, []).append(self.headers.get("Cookie"))
            if self.path == "/spec":
                return self.send(200, JSON, json.dumps(document).encode())
            if self.path == "/transport":
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            if self.path == "/":
                return self.send(200, "text/html", b"""<title>Fixture</title><form method="post">
                    <label>Account <input name="username"></label><label>Secret
                    <input name="password" type="password"></label><button>Sign in</button></form>""")
            if self.path == "/private" and self.headers.get("Cookie") != f"sid={COOKIE}":
                return self.send(401, JSON, b"{}")
            if self.path in replies:
                return self.send(*replies[self.path][:3])
            self.send(404, "", b"")

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send(200, "text/html", b"<title>Fixture</title><p>Member confirmed</p>",
                      [("Set-Cookie", f"sid={COOKIE}; Path=/; HttpOnly")])

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", counts, seen_cookies
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def api(id, path, **kwargs):
    return {"layer": "api", "id": id, "path": path, "expected": None, "status_only": True, **kwargs}


def outcomes(report):
    return {row["rule_id"]: row["outcome"] for row in report["assertions"]}


def test_external_or_recursive_schema_is_rejected():
    for ref in ("https://example.test/schema", "#/components/schemas/Loop"):
        shape = {"$ref": ref}
        with pytest.raises(ApiEvidenceUnavailable, match="unsupported_schema_reference"):
            normalize_schema(shape, {"components": {"schemas": {"Loop": shape}}})
    assert Support.unavailable(httpx.ReadTimeout("fixture timeout"))["code"] == "transport_timeout"


@browser_required
def test_real_http_contracts_and_offline_rescoring(tmp_path):
    with site() as (url, counts, _):
        checks = [api(name.replace("-", "_"), "/" + name, status=204 if name == "empty" else 200,
                      response_contract={"media_type": media}) for name, media in (
                      ("catalog", JSON), ("dispatch", VENDOR_JSON), ("bad-json", JSON), ("null", JSON), ("missing", JSON),
                      ("wrong", JSON), ("empty", None), ("empty-json", JSON), ("media", JSON),
                      ("unsupported", JSON), ("transport", JSON), ("wrong-status", JSON), ("schema-secret-field", JSON))]
        verification = VerificationProfile(checks=checks, openapi_path="/spec")
        workflow = plan(url, [step("ui", "Fixture", [], field="title")])
        report, folder = run_reviewed_workflow(config(tmp_path), workflow, verification=verification,
                                                chooser=Script([action("check")]))
        expected = {"ui": "PASS", "catalog": "PASS", "dispatch": "PASS", "bad_json": "FAIL", "null": "FAIL",
                    "missing": "FAIL", "wrong": "FAIL", "empty": "PASS", "empty_json": "FAIL",
                    "media": "FAIL", "unsupported": "INCONCLUSIVE", "transport": "INCONCLUSIVE",
                    "wrong_status": "FAIL", "schema_secret_field": "PASS"}
        assert outcomes(report) == expected
        assert counts["/spec"] == 1 and counts["/unsupported"] == 0
        records = {check["rule_id"]: check for check in report["assertions"]}
        for name, code in {"bad_json": "malformed_json", "missing": "missing_required_field", "wrong": "wrong_type",
                           "empty_json": "empty_json_body", "media": "unexpected_media_type", "null": "wrong_type",
                           "wrong_status": "unexpected_status"}.items():
            assert records[name]["actual"]["violation"]["code"] == code
        assert records["wrong"]["actual"]["violation"]["observed_type"] == "boolean"
        assert records["missing"]["actual"]["violation"]["path"] == ["count"]
        assert records["unsupported"]["actual"]["code"] == "unsupported_schema_keyword"
        assert records["transport"]["actual"]["code"] == "transport_failure"
        issues = {issue["check_id"]: issue for issue in report["issues"]}
        assert issues["transport"]["category"] == "configuration_environment"
        assert issues["unsupported"]["category"] == "insufficient_evidence"
        job = SimpleNamespace(launch=SimpleNamespace(plan=workflow, verification=verification))
        copied_run = tmp_path / "rescore-copy"
        shutil.copytree(folder, copied_run)
        artifact_path = copied_run / records["wrong"]["evidence_refs"][0]
        artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
        artifact["observed"]["violation"]["code"] = "forged"
        artifact_path.write_text(json.dumps(artifact), encoding="utf-8")
        verified, actual = rescore_observations(job, copied_run, report, expected)
        assert verified == expected and actual["wrong"]["violation"]["code"] == "wrong_type"
        assert "not-evidence" not in json.dumps(report)
        assert "never-store-this-value" not in (folder / records["schema_secret_field"]["evidence_refs"][0]).read_text()


@browser_required
@pytest.mark.parametrize("failure", ["startup", "navigation", "provider"])
def test_independent_api_continues_after_browser_or_provider_failure(tmp_path, monkeypatch, failure):
    def browser_error(*_):
        raise BrowserError("Fixture browser failure")

    class ProviderError(RuntimeError):
        status_code = 429

    def provider_error(*_, **__):
        raise ProviderError("Fixture quota rejection")

    chooser = Script([])
    if failure == "startup":
        monkeypatch.setattr(FunctionalBrowser, "open_browser", browser_error)
    elif failure == "navigation":
        monkeypatch.setattr(FunctionalBrowser, "navigate", browser_error)
    else:
        monkeypatch.setattr(browser_workflow, "model_api_key", lambda _: "fixture-provider")
        monkeypatch.setattr(browser_workflow, "structured_model", lambda *_: SimpleNamespace(invoke=provider_error))
        chooser = None
    with site() as (url, counts, _):
        # A check-only step has no model call to fail.
        actions = ["reload"] if failure == "provider" else []
        workflow = plan(url, [step("ui", "Fixture", actions, field="title")])
        verification = VerificationProfile(checks=[api("public", "/public"),
                                                   api("dependent", "/left", depends_on=["ui"])])
        report, _ = run_reviewed_workflow(config(tmp_path, llm_rate_limit_retries=0), workflow,
                                          verification=verification, chooser=chooser)
        assert report["execution_status"] == "BLOCKED"
        assert outcomes(report)["public"] == "PASS" and outcomes(report)["dependent"] == "BLOCKED"
        assert counts["/public"] == 1 and counts["/left"] == 0
        assert report["stopping_issue"]["code"] == {
            "startup": "browser_startup_failed", "navigation": "browser_failed", "provider": "rate_limit_wait"}[failure]


@browser_required
@pytest.mark.parametrize("login_passes", [True, False])
def test_exact_session_depends_on_a_passed_authentication_check(tmp_path, login_passes):
    with site() as (url, counts, cookies):
        workflow = plan(url, [
            step("login", "Member confirmed" if login_passes else "Another terminal result",
                 ["fill", "submit"], session="member", needs_login=True),
            step("unrelated", "Fixture", [], field="title", session="guest", depends_on=["login"]),
        ], sessions=("member", "guest"))
        credentials = {name: {"username": "fixture-user", "password": "fixture-pass"} for name in ("member", "guest")}
        verification = VerificationProfile(checks=[
            api("public", "/public"), api("member", "/private", session="member", depends_on=["unrelated"]),
            api("wrong_session", "/private", session="guest", depends_on=["login"]),
            api("no_dependency", "/private", session="member"),
        ])
        chooser = Script([action("fill", "Account", data_key="username"),
                          action("fill", "Secret", data_key="password"), action("submit", "Sign in"),
                          action("check"), action("check")])
        report, folder = run_reviewed_workflow(config(tmp_path), workflow, verification=verification,
                                                credentials=credentials, chooser=chooser)
        assert outcomes(report) == {"login": "PASS" if login_passes else "FAIL",
                                    "unrelated": "PASS" if login_passes else "BLOCKED", "public": "PASS",
                                    "member": "PASS" if login_passes else "BLOCKED",
                                    "wrong_session": "BLOCKED", "no_dependency": "BLOCKED"}
        assert counts["/private"] == (1 if login_passes else 0)
        assert cookies.get("/private", []) == ([f"sid={COOKIE}"] if login_passes else [])
        assert cookies["/public"] == [None]
        assert COOKIE not in (folder / "report.json").read_text(encoding="utf-8")


@browser_required
@pytest.mark.parametrize("limit", ["cancel", "deadline", "actions"])
def test_stop_prevents_any_further_requests(tmp_path, monkeypatch, limit):
    original = Support.execute_check
    stop_file = tmp_path / "stop"

    def mark_after_first(self, check):
        original(self, check)
        if check.id == "first":
            if limit == "cancel":
                stop_file.touch()
            elif limit == "deadline":
                self.browser.deadline = time.monotonic() - 1

    monkeypatch.setattr(Support, "execute_check", mark_after_first)
    with site() as (url, counts, _):
        workflow = plan(url, [step("ui", "Fixture", [], field="title")])
        verification = VerificationProfile(checks=[api("first", "/public"), api("second", "/left")])
        cfg = config(tmp_path, stop_file=stop_file, max_actions=2 if limit == "actions" else 60)
        report, _ = run_reviewed_workflow(cfg, workflow, verification=verification, chooser=Script([action("check")]))
        assert outcomes(report)["first"] == "PASS" and counts["/left"] == 0
        assert report["stopping_issue"]["code"] == {
            "cancel": "user_cancelled", "deadline": "time_budget_exhausted", "actions": "action_budget_exhausted"}[limit]


@browser_required
@pytest.mark.parametrize("option_count,requested,expected", [(1, "left", "left"), (2, "right", "right"),
                                                           (2, "unapproved", None)])
def test_optional_selection_is_bounded_and_traced(tmp_path, monkeypatch, option_count, requested, expected):
    from qa_poc.workflow_contracts import BrowserAction

    monkeypatch.setattr(browser_workflow, "model_api_key", lambda _: "fixture-provider")
    selections = []

    def structured(_, schema):
        def invoke(messages, **_):
            if schema is ApiEvidenceChoice:
                selections.append(messages[-1].content)
                parsed = ApiEvidenceChoice(read_id=requested, selection_basis="reviewed_read_purpose")
            else:
                parsed = BrowserAction(action="check", ref="")
            return {"parsed": parsed, "raw": SimpleNamespace(tool_calls=[{"id": "fixture-call"}], usage_metadata={})}
        return SimpleNamespace(invoke=invoke)

    monkeypatch.setattr(browser_workflow, "structured_model", structured)
    with site() as (url, counts, _):
        workflow = plan(url, [step("ui", "Fixture", [], field="title")])
        verification = VerificationProfile(checks=[api("mismatch", "/public", status=201), api("required", "/catalog")],
            optional_api_reads=[{"id": name, "after_check": "mismatch", "path": "/" + name, "purpose": name}
                                for name in ["left", "right"][:option_count]])
        report, folder = run_reviewed_workflow(config(tmp_path), workflow, verification=verification)
        assert outcomes(report) == {"ui": "PASS", "mismatch": "FAIL", "required": "PASS"}
        assert len(selections) == (1 if option_count == 2 else 0)
        assert counts["/left"] == (expected == "left") and counts["/right"] == (expected == "right")
        records = [json.loads(line) for line in (folder / "specialist_decisions.jsonl").read_text().splitlines()]
        trace = next(record for record in records if record["action_id"] == "optional_mismatch")
        assert trace["selected_operation"] == expected
        assert trace["provider_call_id"] == ("fixture-call" if option_count == 2 else None)
        if option_count == 2:
            rationale = trace["model_rationale"]
            assert rationale["basis"] == "reviewed_read_purpose"
            assert rationale["status"] == ("supported" if expected else "unsupported")
            if expected:
                assert rationale["option"]["purpose"] == expected
            else:
                assert "option" not in rationale
        else:
            assert "model_rationale" not in trace
