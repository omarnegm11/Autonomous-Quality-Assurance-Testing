"""Prepare the revised evaluation without launching trials."""
import argparse
import secrets
from itertools import product
from pathlib import Path
from typing import Literal

from pydantic import Field

from .config import ModelBrowserSettings
from .deep_contracts import Digest
from .evaluation_freeze import (MODES, VARIANTS, Target, Trial, check_canary, code_digest,
                                config_snapshot, hash_file, separated, validate_controlled_jobs)
from .experiments import GroundTruth, OpaqueId, PublicJob, TrialTruth, load, write
from .workflow_contracts import Contract

POLICY = "qa-evaluation-v2"
TARGETS = {"dispatch", "library", "shopping", "booking"}
FULL_STACK = {"dispatch", "booking"}
COMPARISON = {"dispatch-reload", "dispatch-cross-layer", "library-required-name", "library-session-isolation",
              "shopping-filtered", "shopping-reload", "booking-delayed-availability", "booking-cross-layer-cleanup"}
SITE = "https://practicetestautomation.com"
PUBLIC_CASES = {
    "login-success": SITE + "/practice-test-login/",
    "invalid-username": SITE + "/practice-test-login/",
    "invalid-password": SITE + "/practice-test-login/",
    "java-filter": SITE + "/practice-test-table/",
    "enrollment-sort": SITE + "/practice-test-table/",
}


class ControlledMatrix(Contract):
    targets: list[Target] = Field(min_length=4, max_length=4)

    @property
    def cases(self):
        return {case.id: target.id for target in self.targets for case in target.cases}

    def validate_scope(self):
        if ({target.id for target in self.targets} != TARGETS or len(self.cases) != 20
                or {target.id for target in self.targets if target.full_stack} != FULL_STACK
                or any(target.independent for target in self.targets) or not COMPARISON <= self.cases.keys()):
            raise ValueError("Revised matrix requires the four reviewed targets and twenty objectives")
        return self


class ControlledSlot(Trial):
    mode: Literal["fixed", "random", "llm"]


class PublicSlot(Contract):
    trial: OpaqueId
    case: str
    repeat: int = Field(ge=1, le=3)
    mode: Literal["fixed", "random", "llm"]


class Pair(Contract):
    specialist: OpaqueId
    single: OpaqueId


class Schedule(Contract):
    controlled: list[ControlledSlot] = Field(min_length=360, max_length=360)
    public: list[PublicSlot] = Field(min_length=45, max_length=45)
    comparison: list[Pair] = Field(min_length=48, max_length=48)


class Deployment(Contract):
    fixture: Digest
    clean_reset_receipt: Digest
    seeded_reset_receipt: Digest


class AccessReview(Contract):
    runner_principal: str = Field(min_length=1)
    denied_inputs: set[Literal["truth", "failure_signatures", "pairing", "seeded_source", "evaluator_store"]]
    receipt: Digest


class ReleaseReview(Contract):
    release: OpaqueId
    evaluator: str = Field(min_length=1)
    deployments: dict[str, Deployment]
    access: AccessReview
    public_preflight_receipt: Digest
    second_laptop_receipt: Digest
    scoring_receipt: Digest
    locale: str = Field(min_length=1)
    chromium: str = Field(min_length=1)
    pricing_revision: str = Field(min_length=1)
    private_canary: str = Field(min_length=24)


def plan_schedule(matrix):
    matrix.validate_scope()
    controlled = [
        ControlledSlot(trial=secrets.token_hex(12), case=case, variant=variant, repeat=repeat, mode=mode)
        for case, variant, repeat, mode in product(matrix.cases, VARIANTS, range(1, 4), MODES)]
    return Schedule(controlled=controlled, public=[
        PublicSlot(trial=secrets.token_hex(12), case=case, repeat=repeat, mode=mode)
        for case, repeat, mode in product(PUBLIC_CASES, range(1, 4), MODES)
    ], comparison=[Pair(specialist=row.trial, single=secrets.token_hex(12)) for row in controlled
                   if row.case in COMPARISON and row.mode == "llm"])


def validate_schedule(matrix, schedule):
    matrix.validate_scope()
    controlled = {row.trial: row for row in schedule.controlled}
    public = {row.trial: row for row in schedule.public}
    single = {row.single for row in schedule.comparison}
    if len(controlled.keys() | public.keys() | single) != 453:
        raise ValueError("Cohorts must use 453 distinct opaque execution IDs")
    if {(row.case, row.variant, row.repeat, row.mode) for row in controlled.values()} != set(
            product(matrix.cases, VARIANTS, range(1, 4), MODES)):
        raise ValueError("Controlled schedule does not contain each required slot")
    if {(row.case, row.repeat, row.mode) for row in public.values()} != set(
            product(PUBLIC_CASES, range(1, 4), MODES)):
        raise ValueError("Public schedule does not contain each required slot")
    specialist_ids = {row.trial for row in controlled.values() if row.case in COMPARISON and row.mode == "llm"}
    if {row.specialist for row in schedule.comparison} != specialist_ids:
        raise ValueError("Comparison must reference the predeclared controlled live slots exactly once")


def read_jobs(directory, expected):
    paths = {path.stem: path for path in directory.glob("*.json")}
    if paths.keys() != set(expected):
        raise ValueError(f"Missing or extra reviewed jobs in {directory.name}")
    jobs = {key: PublicJob.model_validate(load(path)) for key, path in paths.items()}
    if any(key != job.trial or job.evaluation_policy != POLICY for key, job in jobs.items()):
        raise ValueError("Job identifier or evaluation policy does not match the reviewed package")
    return paths, jobs


def stage_jobs(matrix, schedule, approved, runner):
    """Expand approved templates into opaque jobs without copying evaluator metadata."""
    validate_schedule(matrix, schedule)
    templates = {}
    for cohort, cases in (("controlled", matrix.cases), ("public", PUBLIC_CASES)):
        templates[cohort] = {}
        for case in cases:
            source = load(approved / cohort / f"{case}.json")
            templates[cohort][case] = PublicJob.model_validate({
                "trial": case, "mode": "fixed", "launch": source["launch"],
                "fixed": source.get("fixed", source.get("fixed_review_only", [])),
            })
    rows = {"controlled": {}, "public": {}, "single": {}}
    for cohort in ("controlled", "public"):
        for slot in getattr(schedule, cohort):
            template = templates[cohort][slot.case]
            rows[cohort][slot.trial] = PublicJob(
                trial=slot.trial, mode=slot.mode, launch=template.launch, seed=7 + slot.repeat,
                fixed=template.fixed if slot.mode == "fixed" else [],
                agent_layout="specialists" if cohort == "controlled" and slot.mode == "llm" else None,
                evaluation_policy=POLICY,
            )
    for pair in schedule.comparison:
        reference = rows["controlled"][pair.specialist]
        rows["single"][pair.single] = reference.model_copy(update={"trial": pair.single, "agent_layout": "single"})
    runner.mkdir(parents=True, exist_ok=False)
    for cohort, cohort_jobs in rows.items():
        folder = runner / cohort / "jobs"
        folder.mkdir(parents=True)
        for identifier, job in cohort_jobs.items():
            write(folder / f"{identifier}.json", job.model_dump(mode="json"))
    return {cohort: len(jobs) for cohort, jobs in rows.items()}


def validate_release(matrix, schedule, review, truth, runner, evaluator, repo, cfg):
    separated(runner, evaluator)
    validate_schedule(matrix, schedule)
    if (set(review.deployments) != TARGETS or review.locale != cfg.browser_locale
            or review.evaluator == review.access.runner_principal or review.access.denied_inputs != {
                "truth", "failure_signatures", "pairing", "seeded_source", "evaluator_store"}):
        raise ValueError("Deployment, isolation, or environment review is incomplete")
    receipts = {"runner-access": review.access.receipt, "public-preflight": review.public_preflight_receipt,
                "second-laptop": review.second_laptop_receipt, "scoring-review": review.scoring_receipt}
    for target, deploy in review.deployments.items():
        receipts.update({f"{target}-fixture": deploy.fixture, f"{target}-clean-reset": deploy.clean_reset_receipt,
                         f"{target}-seeded-reset": deploy.seeded_reset_receipt})
    for name, digest in receipts.items():
        path = evaluator / "receipts" / f"{name}.json"
        if not path.is_file() or hash_file(path) != digest:
            raise ValueError(f"Missing or changed evaluator receipt: {name}")
    check_canary(runner, review.private_canary)
    controlled_dir = runner / "controlled" / "jobs"
    _, controlled = read_jobs(controlled_dir, (row.trial for row in schedule.controlled))
    controlled_hashes = validate_controlled_jobs(
        matrix, schedule.controlled, truth, controlled_dir, cfg, matrix.cases, version_two=True)
    public_paths, public = read_jobs(runner / "public" / "jobs", (row.trial for row in schedule.public))
    public_launch, fixed_scripts = {}, {}
    for row in schedule.public:
        job = public[row.trial]
        request = job.launch.plan.request
        if (job.mode != row.mode or str(request.target.url) != PUBLIC_CASES[row.case]
                or job.launch.verification is not None or job.agent_layout is not None
                or job.launch.plan.requirements is None):
            raise ValueError("Public jobs must use the documented browser-only cases")
        if public_launch.setdefault(row.case, job.launch) != job.launch:
            raise ValueError("Public modes and repetitions must use the same reviewed launch")
        if {key for mapping in job.launch.plan.requirements for key in mapping.check_ids} != {
            step.id for step in job.launch.plan.steps
        }:
            raise ValueError("Approved mappings must cover every public assertion")
        if job.mode == "fixed" and (len(job.fixed) > cfg.max_actions
                                    or fixed_scripts.setdefault(row.case, job.fixed) != job.fixed):
            raise ValueError("Public fixed scripts differ or exceed the shared budget")
    single_paths, single = read_jobs(runner / "single" / "jobs", (row.single for row in schedule.comparison))
    for pair in schedule.comparison:
        reference, candidate = controlled[pair.specialist], single[pair.single]
        if (candidate.mode != "llm" or candidate.agent_layout != "single"
                or candidate.launch != reference.launch or candidate.seed != reference.seed):
            raise ValueError("Paired runs must share the launch and seed and differ only in model context layout")
    return {
        "policy": POLICY, "release": review.release, "implementation_digest": code_digest(repo),
        "configuration": config_snapshot(cfg), "locale": review.locale, "chromium": review.chromium,
        "cohorts": {"controlled": controlled_hashes, "public": {k: hash_file(v) for k, v in public_paths.items()},
                    "single": {k: hash_file(v) for k, v in single_paths.items()}},
    }


def freeze_release(validated, truth, schedule, runner, evaluator):
    """Publish a marker only after all three ledgers and private receipts exist."""
    marker = runner / "release-v2.json"
    cohort_names = ("controlled", "public", "single")
    outputs = [marker]
    for cohort in cohort_names:
        outputs += [runner / cohort / "seal.json", evaluator / cohort / "truth.json",
                    evaluator / cohort / "sealed-inputs.json"]
    if any(path.exists() for path in outputs):
        raise ValueError("Use new evaluator and runner packages for a release revision")
    by_id = {row.trial: row for row in truth.trials}
    single = GroundTruth(trials=[by_id[pair.specialist].model_copy(update={"trial": pair.single})
                                 for pair in schedule.comparison])
    public = GroundTruth(trials=[TrialTruth(
        trial=row.trial, application="public-practice", mode=row.mode, variant="clean",
        expected={step["id"]: "PASS" for step in load(
            runner / "public" / "jobs" / f"{row.trial}.json")["launch"]["plan"]["steps"]},
    ) for row in schedule.public])
    common = {key: value for key, value in validated.items() if key != "cohorts"}
    seals = {}
    for name, oracle in zip(cohort_names, (truth, public, single), strict=True):
        folder = evaluator / name
        folder.mkdir(exist_ok=True)
        truth_path, seal_path = folder / "truth.json", runner / name / "seal.json"
        write(truth_path, oracle.model_dump(mode="json"))
        write(seal_path, {**common, "cohort": name, "jobs": validated["cohorts"][name]})
        seals[name] = hash_file(seal_path)
        write(folder / "sealed-inputs.json", {"public_seal": seals[name], "truth": hash_file(truth_path)})
    write(marker, {"policy": POLICY, "release": validated["release"], "seals": seals})


def compare_scores(schedule, controlled, single):
    """Join prespecified outcomes without adding reused runs to campaign totals."""
    score_sets = {}
    for name, source, keys in (
        ("controlled", controlled, {slot.trial for slot in schedule.controlled}),
        ("single", single, {pair.single for pair in schedule.comparison}),
    ):
        rows = source["trials"]
        by_id = {row["trial"]: row for row in rows}
        if by_id.keys() != keys or len(by_id) != len(rows):
            raise ValueError(f"Score rows do not match the prespecified {name} ledger")
        score_sets[name] = by_id
    slots = {slot.trial: slot for slot in schedule.controlled}
    pairs = []
    for pair in schedule.comparison:
        slot = slots[pair.specialist]
        left, right = score_sets["controlled"][pair.specialist], score_sets["single"][pair.single]
        if (left["mode"] != "llm" or right["mode"] != "llm" or
                left["variant"] != slot.variant or right["variant"] != slot.variant or
                left["application"] != right["application"]):
            raise ValueError("Comparison scores do not match the reviewed slot")
        pairs.append({
            "case": slot.case, "variant": slot.variant, "repeat": slot.repeat,
            "specialist": {key: left[key] for key in ("trial", "status", "correct_objective", "true_positives",
                                                      "false_positives", "elapsed_seconds", "usage")},
            "single": {key: right[key] for key in ("trial", "status", "correct_objective", "true_positives",
                                                   "false_positives", "elapsed_seconds", "usage")},
        })
    return {
        "pair_count": len(pairs), "additional_executions": len(pairs),
        "correct_objectives": {arm: sum(row[arm]["correct_objective"] for row in pairs)
                               for arm in ("specialist", "single")},
        "pairs": pairs,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    schedule_cmd = commands.add_parser("schedule")
    schedule_cmd.add_argument("legacy_matrix", type=Path)
    schedule_cmd.add_argument("private_schedule", type=Path)
    stage = commands.add_parser("stage")
    for key in ("legacy_matrix", "private_schedule", "approved_templates", "runner"):
        stage.add_argument(key, type=Path)
    for command in ("check", "seal"):
        entry = commands.add_parser(command)
        for key in ("legacy_matrix", "runner", "evaluator"):
            entry.add_argument(key, type=Path)
    compare = commands.add_parser("compare")
    for key in ("legacy_matrix", "private_schedule", "controlled_scores", "single_scores", "output"):
        compare.add_argument(key, type=Path)
    args = parser.parse_args()
    matrix = ControlledMatrix.model_validate({"targets": [
        target for target in load(args.legacy_matrix)["targets"] if target["id"] in TARGETS]})
    if args.command == "schedule":
        if args.private_schedule.exists():
            raise ValueError("Use a new evaluator-only schedule path")
        write(args.private_schedule, plan_schedule(matrix).model_dump(mode="json"))
        return
    if args.command == "stage":
        counts = stage_jobs(matrix, Schedule.model_validate(load(args.private_schedule)),
                            args.approved_templates, args.runner)
        print("Staged opaque jobs: " + ", ".join(f"{name}={count}" for name, count in counts.items()))
        return
    if args.command == "compare":
        if args.output.exists():
            raise ValueError("Use a new output path to preserve previous scores")
        schedule = Schedule.model_validate(load(args.private_schedule))
        validate_schedule(matrix, schedule)
        write(args.output, compare_scores(schedule, load(args.controlled_scores), load(args.single_scores)))
        return
    private = args.evaluator
    if not all((private / name).is_file() for name in ("schedule.json", "review.json", "truth.json")):
        raise ValueError("Evaluator schedule, evaluator-reviewed receipts, and private controlled truth must be provisioned")
    schedule = Schedule.model_validate(load(private / "schedule.json"))
    truth = GroundTruth.model_validate(load(private / "truth.json"))
    result = validate_release(matrix, schedule, ReleaseReview.model_validate(load(private / "review.json")), truth,
                              args.runner, private, Path(__file__).resolve().parents[1], ModelBrowserSettings())
    if args.command == "seal":
        freeze_release(result, truth, schedule, args.runner, private)
        print("Evaluation packages sealed. No trials started.")
    else:
        print("Dry validation passed. Cohorts: " + ", ".join(
            f"{name}={len(rows)}" for name, rows in result["cohorts"].items()))


if __name__ == "__main__":
    main()
