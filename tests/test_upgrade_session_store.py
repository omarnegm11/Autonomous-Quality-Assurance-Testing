import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from phase_c_sites import functional_site
from qa_poc.browser_workflow import run_reviewed_workflow
from qa_poc.config import FixtureSettings
from qa_poc.deep_contracts import VerificationProfile
from qa_poc.deep_verification import compile_reviewed_plan
from qa_poc.experiments import rescore_observations
from test_phase_c import Script, action, config, plan, step


AUDIT = {"id": "store", "layer": "database", "row_count": True, "expected": "zero",
         "table": "sessions", "key_column": "digest", "depends_on": ["logout"],
         "session_audit": {"session": "member", "login_check": "login", "logout_check": "logout",
                           "cookie_name": "session", "storage_key": "sha256"}}


def test_audit_needs_same_reviewed_login_and_logout_session():
    verification = VerificationProfile(database_url_env="QA_VERIFIER_FIXTURE", checks=[AUDIT])
    workflow = plan("http://localhost:3000", [
        step("login", "Welcome", ["submit"], session="member", needs_login=True),
        step("logout", "Signed out", ["submit"], session="guest", depends_on=["login"]),
    ], sessions=["member", "guest"])
    with pytest.raises(ValueError, match="same session"):
        compile_reviewed_plan(workflow, verification)


def test_offline_scoring_distinguishes_removed_cookie_from_retained_synthetic_record(tmp_path):
    verification = VerificationProfile(database_url_env="QA_VERIFIER_FIXTURE", checks=[AUDIT])
    job = SimpleNamespace(launch=SimpleNamespace(plan=SimpleNamespace(steps=[]), verification=verification))
    artifact = tmp_path / "db_evidence/store.json"
    artifact.parent.mkdir()
    report = {"assertions": [{"rule_id": "store", "evidence_refs": ["db_evidence/store.json"]}]}
    # Synthetic evidence only. There is no test deployment or session credential.
    observed = {"method": "read_only_session_store", "session": "member",
                "before": "one", "after": "one", "browser_credential_removed": True}
    for after, outcome in (("one", "FAIL"), ("zero", "PASS")):
        artifact.write_text(json.dumps({"observed": {**observed, "after": after}}), encoding="utf-8")
        results, _ = rescore_observations(job, tmp_path, report, {"store": "PASS"})
        assert results == {"store": outcome}


@pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires Chromium and PostgreSQL")
def test_bounded_row_counts_for_unrelated_predicates(tmp_path, monkeypatch):
    settings = FixtureSettings()
    monkeypatch.setenv("QA_VERIFIER_FIXTURE", settings.verifier_database_url.get_secret_value())
    engine = create_engine(settings.test_database_url.get_secret_value(), connect_args={"connect_timeout": 5})
    role = create_engine(settings.verifier_database_url.get_secret_value())
    verifier = engine.dialect.identifier_preparer.quote(role.url.username)
    role.dispose()
    table = "phase3_counts_" + uuid4().hex[:12]
    try:
        with engine.begin() as db:
            db.execute(text(f"CREATE TABLE {table} (group_key VARCHAR(80), label VARCHAR(80))"))
            db.execute(text(f"INSERT INTO {table} VALUES ('one', 'x'), ('many', 'a'), ('many', 'b'), ('many', 'c')"))
            db.execute(text(f"GRANT SELECT (group_key) ON {table} TO {verifier}"))
        checks = [{"id": key, "layer": "database", "table": table, "key_column": "group_key",
                   "key": value, "row_count": True, "expected": expected}
                  for key, value, expected in [("zero", "O'Brien", "zero"), ("one", "one", "one"),
                                               ("many", "many", "multiple"), ("bad", "many", "one")]]
        profile = VerificationProfile(database_url_env="QA_VERIFIER_FIXTURE", checks=checks)
        with functional_site("library") as (url, _, __):
            workflow = plan(url, [step("ui", "Library", [], field="title")])
            report, folder = run_reviewed_workflow(config(tmp_path), workflow, verification=profile,
                                                    chooser=Script([action("check")]))
        expected = {"ui": "PASS", "zero": "PASS", "one": "PASS", "many": "PASS", "bad": "FAIL"}
        assert {row["rule_id"]: row["outcome"] for row in report["assertions"]} == expected
        assert report["assertions"][-1]["actual"] == "multiple"
        job = SimpleNamespace(launch=SimpleNamespace(plan=workflow, verification=profile))
        assert rescore_observations(job, folder, report, expected)[0] == expected
    finally:
        with engine.begin() as db:
            db.execute(text(f"DROP TABLE IF EXISTS {table}"))
        engine.dispose()
