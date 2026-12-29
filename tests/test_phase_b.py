import json
import os
import subprocess
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from qa_poc.browser_adapter import run_browser_plan
from qa_poc.config import BrowserSettings
from qa_poc.contracts import AssertionSpec, Capability, TargetProfile, TestObjective as Objective, TestPlan as Plan
from qa_poc.schemas import Blackboard, Outcome


def spec(rule_id, field="title", expected="Garden supplies", depends_on=()):
    return AssertionSpec(rule_id=rule_id, workflow_id="catalog", expected=expected,
                         observation_field=field, depends_on=depends_on, required_capabilities={Capability.BROWSER})


@pytest.mark.parametrize("assertions", [
    [spec("duplicate"), spec("duplicate")],
    [spec("unknown_dep", depends_on=("unknown",))],
    [spec("first", depends_on=("second",)), spec("second", depends_on=("first",))],
])
def test_plan_rejects_invalid_dependencies(assertions):
    with pytest.raises(ValueError):
        Plan(objective=Objective(description="Check catalog"), assertions=assertions)


def test_registry_enforces_capabilities_and_prior_passing_assertions():
    board = Blackboard(run_id="test", mode="browser_observation")
    assert not board.target_rules
    board.register_plan(Plan(objective=Objective(description="Check catalog"),
                             assertions=[spec("first"), spec("dependent", depends_on=("first",))]))

    def record(rule_id, passed):
        return board.record_assertion(rule_id, passed, "expected", "actual", [], "observe")

    with pytest.raises(ValueError, match="capabilities"):
        record("first", True)
    board.capabilities.add(Capability.BROWSER)
    with pytest.raises(ValueError, match="dependencies"):
        record("dependent", True)
    record("first", False)
    record("first", True)
    assert board.assertions["first"].outcome == Outcome.FAIL
    with pytest.raises(ValueError, match="dependencies"):
        record("dependent", True)


@contextmanager
def catalog_server():
    class Catalog(BaseHTTPRequestHandler):
        def do_GET(self):
            page = b"<html><head><title>Garden supplies</title></head><body><h1>Seeds and bulbs</h1></body></html>"
            self.send_response(404 if self.path == "/missing" else 200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Catalog) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires locally installed Chromium")
def test_real_browser_plan_and_cli_without_database_configuration(tmp_path, monkeypatch):
    browsers = BrowserSettings().browsers_path.resolve()
    config = BrowserSettings(_env_file=None, browsers_path=browsers, runs_dir=tmp_path / "custom")
    plan = Plan(objective=Objective(description="Verify the garden catalog"),
                assertions=[spec("catalog_available", "status", 200),
                            spec("catalog_heading", "visible_text", "Seeds and bulbs", ("catalog_available",))])

    def incompatible_database(*args, **kwargs):
        pytest.fail("The browser-only adapter must not open PostgreSQL")

    monkeypatch.setattr("sqlalchemy.create_engine", incompatible_database)
    with catalog_server() as url:
        result, folder = run_browser_plan(config, TargetProfile(url=url), plan)
        assert result["cleanup"]["outcome"] == "PASS"
        assert result["capabilities"] == ["browser"]
        assert [(check["rule_id"], check["outcome"]) for check in result["assertions"]] == [
            ("catalog_available", "PASS"), ("catalog_heading", "PASS")]
        for check in result["assertions"]:
            assert check["evidence_refs"]
            assert all((folder / ref).is_file() for ref in check["evidence_refs"])
        snapshot = Blackboard.model_validate_json((folder / "shared_state.json").read_text(encoding="utf-8"))
        assert snapshot.plan == plan
        assert snapshot.observations[0]["title"] == "Garden supplies"

        blocked, _ = run_browser_plan(config, TargetProfile(url=url + "/missing"), plan)
        assert [check["outcome"] for check in blocked["assertions"]] == ["FAIL", "BLOCKED"]

        excluded = {"TEST_DATABASE_URL", "VERIFIER_DATABASE_URL",
                    "GROQ_API_KEY", "LLM_API_KEY"}
        env = {key: value for key, value in os.environ.items() if key.upper() not in excluded}
        env.update(BROWSERS_PATH=str(browsers), RUNS_DIR=str(tmp_path / "cli"))
        run = subprocess.run([sys.executable, "-m", "qa_poc.cli", "observe", "--url", url,
                              "--objective", "Verify the catalog title", "--expect-title", "Garden supplies"],
                             cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
        assert run.returncode == 0, run.stdout + run.stderr
        path, = (tmp_path / "cli").glob("*/report.json")
        assert all(check["outcome"] == "PASS" for check in json.loads(path.read_text(encoding="utf-8"))["assertions"])
