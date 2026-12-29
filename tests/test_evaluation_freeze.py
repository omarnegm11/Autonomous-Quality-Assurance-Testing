import json
from pathlib import Path

import pytest

from qa_poc.config import ModelBrowserSettings
from qa_poc.evaluation_freeze import Matrix, Review, check_canary, schedule, seal, verify_job
from qa_poc.experiments import GroundTruth, load, write
from scripts.phase_e_pilot import job_for


def test_freeze_checks_all_pairs_and_rejects_drift(tmp_path):
    matrix = Matrix.model_validate(load(Path("docs/phase-e-matrix.json")))
    rows = schedule(matrix)
    assert len(rows) == 450 and len({row["trial"] for row in rows}) == 450
    assert sum(row["variant"] == "clean" and row["mode"] == "llm" for row in rows) == 75
    repo = tmp_path / "release"
    (repo / "qa_poc").mkdir(parents=True)
    module = repo / "qa_poc" / "example.py"
    module.write_text("x = 1", encoding="utf-8")
    public, private = tmp_path / "runner", tmp_path / "evaluator"
    jobs = public / "jobs"
    jobs.mkdir(parents=True)
    private.mkdir()
    apps = {c.id: target.id for target in matrix.targets for c in target.cases}
    digest = "a" * 64
    review = Review(release="test-fixture", independent_owner="Synthetic metadata for this test",
                    holdout_digest=digest, fixture_digests=dict.fromkeys(apps.values(), digest),
                    reset_protocol=dict.fromkeys(apps.values(), "Restore starting state"),
                    locale="en-US", chromium="fixture", pricing_revision="fixture",
                    private_canary="THIS_TESTS_THE_PRIVATE_CANARY", trials=[
                        dict((k, row[k]) for k in ("trial", "case", "repeat", "variant")) for row in rows])
    oracle = []
    for row in rows:
        seeded = row["variant"] == "seeded"
        job = job_for(row["trial"], row["mode"], "http://localhost:8000", "Show", "Ready", True)
        body = job.model_dump(mode="json")
        expected = {"visible_result": "FAIL" if seeded else "PASS"}
        if row["case"] in {"dispatch-cross-layer", "dispatch-cleanup", "booking-cross-layer-cleanup"}:
            body["launch"]["plan"]["request"]["allow_submit"] = True
            body["launch"]["verification"] = {
                "database_url_env": "QA_VERIFIER_SYNTHETIC",
                "checks": [
                    {"id": "api_check", "layer": "api", "path": "/status", "expected": "fixture"},
                    {"id": "db_check", "layer": "database", "table": "example", "key_column": "id",
                     "key": 1, "column": "label", "expected": "fixture"},
                ],
            }
            expected.update(api_check="PASS", db_check="PASS")
        reload_required = row["case"] in {"dispatch-reload", "shopping-reload"}
        if reload_required:
            body["launch"]["plan"]["steps"][0]["actions"].append("reload")
        cleanup = row["case"] in {"dispatch-cleanup", "booking-cross-layer-cleanup"}
        if cleanup:
            body["launch"]["verification"]["resources"] = {
                "submit_path": "/reserve", "lookup_path": "/records", "lookup_parameter": "reference",
                "marker_alias": "marker", "id_field": "id", "owner_field": "owner",
                "item_path": "/records/{id}", "remove": True,
            }
        write(jobs / f'{row["trial"]}.json', body)
        oracle.append({"trial": row["trial"], "application": apps[row["case"]], "mode": row["mode"],
                       "variant": row["variant"], "expected": expected, "require_verified_removal": cleanup and not seeded,
                       "required_reload_step": "visible_result" if reload_required else None,
                       "failure_signatures": {"visible_result": {"observed": "Unavailable"}} if seeded else {}})
    truth = GroundTruth.model_validate({"trials": oracle})
    cfg = ModelBrowserSettings(_env_file=None)
    frozen = seal(matrix, review, truth, public, private, repo, cfg)
    seal_path = public / "seal.json"
    write(seal_path, frozen)
    job_path = next(jobs.glob("*.json"))
    verify_job(seal_path, job_path, repo, cfg)
    with pytest.raises(ValueError, match="configuration"):
        verify_job(seal_path, job_path, repo, cfg.model_copy(update={"max_actions": cfg.max_actions + 1}))
    module.write_text("x = 2", encoding="utf-8")
    with pytest.raises(ValueError, match="Implementation"):
        verify_job(seal_path, job_path, repo, cfg)
    module.write_text("x = 1", encoding="utf-8")
    job_data = load(job_path)
    job_data["seed"] += 1
    write(job_path, job_data)
    with pytest.raises(ValueError, match="reviewed job"):
        verify_job(seal_path, job_path, repo, cfg)
    changed_truth = next(row for row in truth.trials if row.variant == "seeded")
    signature = changed_truth.failure_signatures["visible_result"]
    signature.observed = "different"
    with pytest.raises(ValueError, match="signatures must agree"):
        seal(matrix, review, truth, public, private, repo, cfg)
    signature.observed = "Unavailable"
    paired = load(job_path)
    original_launch = paired["launch"]["name"]
    paired["launch"]["name"] = "Different launch"
    write(job_path, paired)
    with pytest.raises(ValueError, match="same approved launch"):
        seal(matrix, review, truth, public, private, repo, cfg)
    paired["launch"]["name"] = original_launch
    write(job_path, paired)
    job_path.unlink()
    with pytest.raises(ValueError, match="trial slots"):
        seal(matrix, review, truth, public, private, repo, cfg)
    (public / "trace.json").write_text(json.dumps(review.private_canary), encoding="utf-8")
    with pytest.raises(ValueError, match="canary"):
        check_canary(public, review.private_canary)
