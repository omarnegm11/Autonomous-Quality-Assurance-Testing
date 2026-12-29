import os
from pathlib import Path

import pytest

from qa_poc.browser_workflow import ModelActions
from qa_poc.browser_workflow import run_reviewed_workflow
from qa_poc.config import ModelBrowserSettings
from qa_poc.evaluation_freeze import hash_file, verify_job
from qa_poc.evaluation_release import (COMPARISON, POLICY, PUBLIC_CASES, TARGETS, ControlledMatrix, ReleaseReview,
                                       compare_scores, freeze_release, plan_schedule, stage_jobs, validate_release,
                                       validate_schedule)
from qa_poc.experiments import GroundTruth, PublicJob, load, run_public_job, write
from scripts.phase_e_pilot import job_for
from scripts.public_evaluation_drafts import drafts
from test_phase_c import Script, config, plan, step
from test_upgrade_api import site


def matrix():
    return ControlledMatrix(targets=[t for t in load(Path("docs/phase-e-matrix.json"))["targets"]
                                     if t["id"] in TARGETS])


def test_revised_schedule_reuses_only_predeclared_specialist_slots():
    catalog = matrix()
    schedule = plan_schedule(catalog)
    validate_schedule(catalog, schedule)
    assert sum(row.variant == "clean" and row.mode == "llm" for row in schedule.controlled) == 60
    assert len({row.trial for row in schedule.controlled}) == 360
    assert len({row.trial for row in schedule.public}) == 45
    paired = {row.specialist for row in schedule.comparison}
    assert len(paired) == 48
    assert {row.case for row in schedule.controlled if row.trial in paired} == COMPARISON
    slots = {row.trial: row for row in schedule.controlled}
    def score_row(row, trial, status):
        return {"trial": trial, "mode": row.mode, "variant": row.variant, "application": catalog.cases[row.case],
                "status": status, "correct_objective": False, "true_positives": 0, "false_positives": 0,
                "elapsed_seconds": None, "usage": {}}

    controlled = {"trials": [score_row(row, row.trial, "REPORTED") for row in schedule.controlled]}
    single = {"trials": [score_row(slots[row.specialist], row.single, "MISSING") for row in schedule.comparison]}
    comparison = compare_scores(schedule, controlled, single)
    assert comparison["pair_count"] == comparison["additional_executions"] == 48
    assert all(row["single"]["status"] == "MISSING" for row in comparison["pairs"])
    schedule.comparison[0].single = schedule.public[0].trial
    with pytest.raises(ValueError, match="distinct opaque"):
        validate_schedule(catalog, schedule)


def test_model_layout_changes_context_without_changing_action_schema():
    cfg = ModelBrowserSettings(_env_file=None)
    specialist, single = ModelActions(cfg, "specialists"), ModelActions(cfg, "single")
    for chooser in (specialist, single):
        chooser.remember("ui_explorer", "navigate")
        chooser.remember("api_explorer", "health")
    args = {"actions": ["check"], "step_id": "current"}
    assert specialist.with_context("ui_explorer", args)["recent_decisions"] == [
        {"role": "ui_explorer", "operation": "navigate"}]
    assert single.with_context("ui_explorer", args) == {
        **args, "recent_decisions": [{"role": "ui_explorer", "operation": "navigate"},
                                    {"role": "api_explorer", "operation": "health"}]}


def test_public_drafts_cover_documented_cases_without_approval_or_secrets():
    candidates = dict(drafts())
    assert set(candidates) == set(PUBLIC_CASES)
    assert all(not job["launch"]["approved"] for job in candidates.values())
    for case, job in candidates.items():
        assert job["launch"]["plan"]["request"]["target"]["url"] == PUBLIC_CASES[case]
        assert job["launch"]["plan"]["requirements"]
    positive = candidates["login-success"]["launch"]["plan"]
    logout = positive["steps"][-1]
    assert logout["field"] == "visible_control" and logout["expected"] == "Log out"


@pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires Chromium")
def test_public_control_assertion_uses_browser_evidence(tmp_path):
    with site() as (url, _, __):
        readiness = {"conditions": [{"kind": "loading_complete"}], "timeout_ms": 1500}
        workflow = plan(url, [
            step("visible", "Sign in", [], field="visible_control", match="equals", readiness=readiness),
            step("missing", "Log out", [], field="visible_control", match="equals", readiness=readiness),
        ])
        report, folder = run_reviewed_workflow(config(tmp_path), workflow, chooser=Script([]))
    assert [check["outcome"] for check in report["assertions"]] == ["PASS", "FAIL"]
    ref = report["assertions"][0]["evidence_refs"][0]
    assert any(control["label"] == "Sign in" for control in load(folder / ref)["controls"])


def test_dry_release_validates_all_cohorts_and_rejects_missing_evaluator_evidence(tmp_path):
    catalog = matrix()
    schedule = plan_schedule(catalog)
    repo = tmp_path / "source"
    (repo / "qa_poc").mkdir(parents=True)
    (repo / "qa_poc" / "fixture.py").write_text("pass", encoding="utf-8")
    runner, evaluator = tmp_path / "runner", tmp_path / "evaluator"
    for cohort in ("controlled", "public", "single"):
        (runner / cohort / "jobs").mkdir(parents=True)
    receipts = evaluator / "receipts"
    receipts.mkdir(parents=True)

    def receipt(name):
        path = receipts / f"{name}.json"
        write(path, {"synthetic_fixture": name})
        return hash_file(path)

    review = ReleaseReview.model_validate({
        "release": "fixture-only", "evaluator": "fixture-evaluator", "locale": "en-US",
        "chromium": "fixture", "pricing_revision": "fixture", "private_canary": "PRIVATE_SYNTHETIC_CANARY_FOR_QA",
        "deployments": {target: {"fixture": receipt(f"{target}-fixture"),
                                 "clean_reset_receipt": receipt(f"{target}-clean-reset"),
                                 "seeded_reset_receipt": receipt(f"{target}-seeded-reset")} for target in TARGETS},
        "access": {"runner_principal": "fixture-runner", "receipt": receipt("runner-access"),
                   "denied_inputs": ["truth", "failure_signatures", "pairing", "seeded_source", "evaluator_store"]},
        "public_preflight_receipt": receipt("public-preflight"),
        "second_laptop_receipt": receipt("second-laptop"), "scoring_receipt": receipt("scoring-review"),
    })
    expected = []
    jobs = {}

    def job(trial, mode, url):
        payload = job_for(trial, mode, url, "Show", "Ready", True).model_dump(mode="json")
        payload["evaluation_policy"] = POLICY
        payload["launch"]["plan"]["requirements"] = [
            {"id": "visible", "outcome_index": 0, "check_ids": ["visible_result"]}]
        return payload

    for row in schedule.controlled:
        case = next(case for target in catalog.targets for case in target.cases if case.id == row.case)
        body = job(row.trial, row.mode, "http://localhost:8000")
        if row.mode == "llm":
            body["agent_layout"] = "specialists"
        seeded = row.variant == "seeded"
        values = {"visible_result": "FAIL" if seeded else "PASS"}
        plan = body["launch"]["plan"]
        if case.requires_reload:
            plan["steps"][0]["actions"].append("reload")
        if catalog.cases[row.case] in {"dispatch", "booking"}:
            checks = [{"id": "api", "layer": "api", "path": "/status", "expected": "Ready"},
                      {"id": "db", "layer": "database", "table": "test", "key_column": "id",
                       "key": 1, "column": "status", "expected": "Ready"}]
            body["launch"]["verification"] = {"checks": checks, "database_url_env": "QA_VERIFIER_FIXTURE"}
            plan["requirements"][0]["check_ids"].extend(["api", "db"])
            values.update(api="PASS", db="PASS")
        if case.requires_removal:
            plan["request"]["allow_submit"] = True
            body["launch"]["verification"]["resources"] = {
                "submit_path": "/save", "lookup_path": "/records", "lookup_parameter": "reference",
                "id_field": "id", "owner_field": "owner", "item_path": "/records/{id}", "remove": True}
        if row.mode == "fixed":
            approved = tmp_path / "approved" / "controlled"
            approved.mkdir(parents=True, exist_ok=True)
            write(approved / f"{row.case}.json", body)
        jobs[row.trial] = body
        write(runner / "controlled/jobs" / f"{row.trial}.json", body)
        expected.append({"trial": row.trial, "application": catalog.cases[row.case], "mode": row.mode,
                         "variant": row.variant, "expected": values,
                         "failure_signatures": {"visible_result": {"observed": "Delayed"}} if seeded else {},
                         "require_verified_removal": case.requires_removal and not seeded,
                         "required_reload_step": "visible_result" if case.requires_reload else None})
    for row in schedule.public:
        body = job(row.trial, row.mode, PUBLIC_CASES[row.case])
        write(runner / "public/jobs" / f"{row.trial}.json", body)
        if row.mode == "fixed":
            approved = tmp_path / "approved" / "public"
            approved.mkdir(parents=True, exist_ok=True)
            write(approved / f"{row.case}.json", body)
    for pair in schedule.comparison:
        write(runner / "single/jobs" / f"{pair.single}.json",
              {**jobs[pair.specialist], "trial": pair.single, "agent_layout": "single"})
    truth = GroundTruth.model_validate({"trials": expected})
    cfg = ModelBrowserSettings(_env_file=None)
    result = validate_release(catalog, schedule, review, truth, runner, evaluator, repo, cfg)
    assert {key: len(rows) for key, rows in result["cohorts"].items()} == {
        "controlled": 360, "public": 45, "single": 48}
    assert review.private_canary not in str(result) and "seeded_source" not in str(result)
    staged = tmp_path / "staged"
    assert stage_jobs(catalog, schedule, tmp_path / "approved", staged) == {
        "controlled": 360, "public": 45, "single": 48}
    staged_result = validate_release(catalog, schedule, review, truth, staged, evaluator, repo, cfg)
    assert staged_result["cohorts"].keys() == result["cohorts"].keys()
    path = next((runner / "controlled/jobs").glob("*.json"))
    with pytest.raises(ValueError, match="release settings"):
        run_public_job(PublicJob.model_validate(load(path)), cfg, tmp_path / "unexpected.json")
    freeze_release(result, truth, schedule, runner, evaluator)
    seal = runner / "controlled/seal.json"
    assert verify_job(seal, path, repo, cfg) == "fixture"
    assert not (runner / "controlled/truth.json").exists()
    (runner / "release-v2.json").unlink()
    with pytest.raises(ValueError, match="release marker"):
        verify_job(seal, path, repo, cfg)
    pair = schedule.comparison[0]
    path = runner / "single/jobs" / f"{pair.single}.json"
    body = load(path)
    write(path, {**body, "seed": body["seed"] + 1})
    with pytest.raises(ValueError, match="same|share"):
        validate_release(catalog, schedule, review, truth, runner, evaluator, repo, cfg)
    write(path, body)
    (receipts / "runner-access.json").unlink()
    with pytest.raises(ValueError, match="runner-access"):
        validate_release(catalog, schedule, review, truth, runner, evaluator, repo, cfg)
