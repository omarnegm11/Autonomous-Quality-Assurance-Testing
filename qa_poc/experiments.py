"""Run a public experiment job or score completed runs offline.

Runner jobs contain only a reviewed test request and execution settings.
Scoring is a separate command. It never starts a browser or calls a model.
"""
import argparse
import json
import random
import re
import time
from collections import Counter
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, JsonValue, model_validator

from .browser_workflow import retry_settings, run_reviewed_workflow
from .config import ModelBrowserSettings
from .contracts import RankedAction
from .dashboard_workflows import BrowserLaunch
from .evaluators import browser_value, matches, observation_ready
from .readiness import required_actions_completed, session_proof
from .workflow_contracts import ActionName, BrowserAction, Contract

OpaqueId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")]
Mode = Literal["fixed", "random", "llm", "adaptive"]


class FixedAction(Contract):
    step: OpaqueId
    action: ActionName
    label: str = ""
    role: str = ""
    form: str = Field(default="", exclude_if=lambda value: not value)
    data_key: str = ""
    checked: bool = True


class PublicJob(Contract):
    trial: OpaqueId
    mode: Mode
    launch: BrowserLaunch
    seed: int = 7
    fixed: list[FixedAction] = Field(default_factory=list, max_length=60)
    agent_layout: Literal["specialists", "single"] | None = Field(default=None, exclude_if=lambda value: value is None)
    evaluation_policy: Literal["qa-evaluation-v2"] | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_script(self):
        if self.agent_layout and self.mode != "llm":
            raise ValueError("Operator layout applies only to live model trials")
        if self.mode != "fixed" and self.fixed:
            raise ValueError("Only the fixed comparator receives the reviewed action script")
        if self.mode == "fixed" and not self.fixed:
            raise ValueError("The fixed comparator needs a reviewed action script")
        actions = {step.id: set(step.actions) for step in self.launch.plan.steps}
        if any(item.action not in actions.get(item.step, ()) for item in self.fixed):
            raise ValueError("Fixed actions must be permitted by the reviewed plan")
        return self


class FailureSignature(Contract):
    observed: JsonValue
    match: Literal["equals", "contains"] = "equals"


class TrialTruth(Contract):
    trial: OpaqueId
    application: str = Field(min_length=1)
    mode: Mode
    variant: Literal["clean", "seeded"]
    expected: dict[OpaqueId, Literal["PASS", "FAIL"]] = Field(min_length=1)
    failure_signatures: dict[OpaqueId, FailureSignature] = Field(default_factory=dict)
    require_verified_removal: bool = False
    required_reload_step: OpaqueId | None = None

    @model_validator(mode="after")
    def variable_matches_expected(self):
        seeded = {key for key, outcome in self.expected.items() if outcome == "FAIL"}
        if bool(seeded) != (self.variant == "seeded") or seeded != set(self.failure_signatures):
            raise ValueError("Each seeded assertion requires an independently specified observed failure signature")
        return self


class GroundTruth(Contract):
    trials: list[TrialTruth] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_trials(self):
        if len({row.trial for row in self.trials}) != len(self.trials):
            raise ValueError("Trial identifiers must be unique")
        return self


class FixedChooser:
    def __init__(self, actions):
        self.by_step = {}
        for item in actions:
            self.by_step.setdefault(item.step, []).append(item)

    def choose(self, browser, role, payload):
        queue = self.by_step.get(payload["step_id"], [])
        if not queue:
            return None, None
        item = queue[0]
        controls = [c for c in payload["observation"]["controls"]
                    if c["label"] == item.label and not c["disabled"]
                    and (not item.role or c["role"] == item.role)
                    and (not item.form or c.get("form") == item.form)
                    and (item.action != "click" or (c["input_type"] != "submit" and not c.get("external_navigation")))]
        if item.label and len(controls) != 1:
            groups = {control.get("link_group") for control in controls}
            if item.action != "click" or len(groups) != 1 or None in groups:
                return None, None
        queue.pop(0)
        return BrowserAction(action=item.action, ref=controls[0]["ref"] if item.label else "",
                             data_key=item.data_key, checked=item.checked), None


class SeededChooser:
    def __init__(self, seed):
        self.random = random.Random(seed)

    @staticmethod
    def candidates(payload):
        permitted = set(payload["actions"])
        candidates = [BrowserAction(action=name) for name in ("navigate", "reload", "wait", "check") if name in permitted]
        for control in payload["observation"]["controls"]:
            if control["disabled"]:
                continue
            ref = control["ref"]
            input_type = control["input_type"]
            role = control["role"]
            if (role in {"link", "button"} and input_type != "submit" and "click" in permitted
                    and not control.get("external_navigation")):
                candidates.append(BrowserAction(action="click", ref=ref))
            if role == "button" and "submit" in permitted:
                candidates.append(BrowserAction(action="submit", ref=ref))
            if role in {"checkbox", "radio", "switch"} and "toggle" in permitted:
                candidates.append(BrowserAction(action="toggle", ref=ref, checked=not control["checked"]))
            if role in {"textbox", "spinbutton"} and "fill" in permitted:
                for key in payload["data_keys"]:
                    if (input_type == "password") == (key == "password"):
                        candidates.append(BrowserAction(action="fill", ref=ref, data_key=key))
            if role == "combobox" and "select" in permitted:
                candidates.extend(BrowserAction(action="select", ref=ref, data_key=key) for key in payload["data_keys"])
        return candidates

    def choose(self, browser, role, payload):
        candidates = self.candidates(payload)
        return (self.random.choice(candidates), None) if candidates else (None, None)


class AdaptiveChooser(SeededChooser):
    """Rank only currently permitted operations, using fresh controls after each action."""
    TRACE_LIMIT = 20

    def __init__(self, *, label_overlap=True):
        self.used = set()
        self.label_overlap = label_overlap

    def choose(self, browser, role, payload):
        action, _, _ = self.choose_ranked(payload)
        return action, None

    def choose_ranked(self, payload):
        controls = {c["ref"]: c for c in payload["observation"]["controls"]}
        goal = set(re.findall(r"\w+", str(payload["step"]).lower()))

        def signature(a):
            control = controls.get(a.ref, {})
            return (payload["step_id"], a.action, control.get("label"), a.data_key)

        def rank(a):
            if a.action == "check":
                return 0, ["Verification fallback"]
            if signature(a) in self.used:
                return -1, ["Already proposed in this step"]
            label = str(controls.get(a.ref, {}).get("label", "")).lower()
            hits = len(goal.intersection(re.findall(r"\w+", label))) if self.label_overlap else 0
            base = {"fill": 100, "select": 100, "navigate": 90, "click": 60, "toggle": 55, "submit": 40,
                    "reload": 20, "wait": 10}.get(a.action, 1)
            score = base + hits
            reasons = [f"{a.action} priority: {base}"]
            if hits:
                reasons.append(f"Goal words in control label: +{hits}")
            if a.action in {"fill", "select"}:
                if a.data_key.lower() in label:
                    score += 20
                    reasons.append("Data alias matches control label: +20")
            return score, reasons

        ranked = [(action, *rank(action)) for action in self.candidates(payload)]
        ranked.sort(key=lambda row: row[1], reverse=True)
        choice = ranked[0][0] if ranked and ranked[0][1] >= 0 else None
        if choice is not None:
            self.used.add(signature(choice))
        trace = [RankedAction(operation=action.action, control_ref=action.ref, data_alias=action.data_key,
                              score=score, reasons=reasons)
                 for action, score, reasons in ranked[:self.TRACE_LIMIT]]
        return choice, trace, len(ranked)


def selection(plan, mode, fixed=(), seed=7):
    if mode == "fixed":
        permitted = {step.id: step.actions for step in plan.steps}
        if not fixed or any(a.action not in permitted.get(a.step, ()) for a in fixed):
            raise ValueError("Supply a nonempty fixed script limited to the reviewed actions")
        chooser = FixedChooser(fixed)
    elif fixed:
        raise ValueError("Only fixed mode accepts an action script")
    elif mode == "adaptive":
        chooser = AdaptiveChooser()
    elif mode == "random":
        chooser = SeededChooser(seed)
    elif mode == "llm":
        chooser = None
    else:
        raise ValueError("Unknown website strategy")
    return {"chooser": chooser, "selection_label": "browser_" + mode}


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def run_public_job(job, cfg, manifest, settings=None):
    if job.evaluation_policy and settings is None:
        raise ValueError("Final evaluation jobs require verified release settings")
    if manifest.exists():
        raise ValueError("Use a new manifest path for each attempt")
    job.launch.check_local_references()
    started = time.monotonic()
    row = {"trial": job.trial, "mode": job.mode, "seed": job.seed,
           "settings": settings or {**retry_settings(cfg), "max_actions": cfg.max_actions}, "status": "STARTED"}
    if job.agent_layout:
        row["agent_layout"] = job.agent_layout
    write(manifest, row)
    try:
        result, folder = run_reviewed_workflow(
            cfg, job.launch.plan, verification=job.launch.verification,
            credentials=job.launch.resolve_credentials(), **selection(job.launch.plan, job.mode, job.fixed, job.seed),
            agent_layout=job.agent_layout,
        )
        row.update(run_id=result["run_id"], status="REPORTED")
    except BaseException as exc:
        row.update(status="RUNNER_ERROR", error_type=type(exc).__name__)
        raise
    finally:
        row["elapsed_seconds"] = round(time.monotonic() - started, 3)
        write(manifest, row)
    return result, folder


def backed_assertions(folder, report):
    folder = folder.resolve()
    outcomes = {}
    for check in report.get("assertions", []):
        outcome = check["outcome"]
        refs = check.get("evidence_refs", [])
        if outcome in {"PASS", "FAIL"} and not (
            refs and all((folder / ref).resolve().is_relative_to(folder) and (folder / ref).is_file() for ref in refs)
        ):
            outcome = "UNSUPPORTED_VERDICT"
        outcomes[check["rule_id"]] = outcome
    return outcomes


def backed_readiness_trigger(folder, step, artifact, check):
    if step.readiness is None or step.readiness.after_action is None:
        return True
    trace = folder / "tool_events.jsonl"
    if not trace.resolve().is_relative_to(folder.resolve()) or not trace.is_file():
        return False
    trigger = artifact["readiness"]["trigger"]
    before, after = trigger.get("action_id", ""), check.get("action_id", "")
    if not all(re.fullmatch(r"action_[0-9]{4,}", item) for item in (before, after)):
        return False
    if int(before.split("_")[-1]) >= int(after.split("_")[-1]):
        return False
    completed = []
    session_identifiers = {step.session, session_proof(step.session)}
    for line in trace.read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        proposal, result = event["proposal"], event["result"]
        if proposal.get("goal_id") != step.id or result.get("ok") is not True:
            continue
        evidence = proposal.get("arguments", {})
        action_id = result.get("action_id", "")
        if action_id == before and proposal.get("tool") == trigger["action"]:
            # Historical single-trigger runs used empty action arguments.
            if not evidence and not step.readiness.prerequisites and "session" not in trigger:
                return True
            return (evidence == trigger and evidence.get("session") in session_identifiers
                    and required_actions_completed(step.readiness, completed))
        if (re.fullmatch(r"action_[0-9]{4,}", action_id) and
                int(action_id.split("_")[-1]) < int(before.split("_")[-1]) and
                evidence.get("session") in session_identifiers and evidence.get("action_id") == action_id
                and evidence.get("action") == proposal.get("tool")):
            completed.append(evidence)
    return False


def rescore_observations(job, folder, report, outcomes):
    """Independently recompute conclusive assertions using approved expectations."""
    from .api_contract import response_violation

    steps = {step.id: step for step in job.launch.plan.steps}
    profile = job.launch.verification
    deep = {check.id: check for check in profile.checks} if profile else {}
    result, actuals = dict(outcomes), {}
    for recorded in report.get("assertions", []):
        key = recorded["rule_id"]
        if outcomes[key] not in {"PASS", "FAIL"}:
            continue
        try:
            ref, = recorded["evidence_refs"]
            if key in steps and ref.startswith("browser_evidence/"):
                step = steps[key]
                artifact = load(folder / ref)
                if not observation_ready(step, artifact) or not backed_readiness_trigger(folder, step, artifact, recorded):
                    raise ValueError("Readiness evidence missing")
                actual = browser_value(step, artifact)
                passed = matches(step.expected, actual, step.match)
            elif key in deep:
                check = deep[key]
                expected_prefix = "api_evidence/" if check.layer == "api" else "db_evidence/"
                if not ref.startswith(expected_prefix):
                    raise ValueError("Unexpected verification evidence type")
                artifact = load(folder / ref)
                actual = artifact["observed"]
                if check.layer != "api":
                    if check.session_audit:
                        if (actual["method"] != "read_only_session_store" or actual["before"] != "one"
                                or actual["session"] != check.session_audit.session
                                or type(actual["browser_credential_removed"]) is not bool
                                or actual["after"] not in ("zero", "one", "multiple")):
                            raise ValueError("Invalid session-store evidence")
                        passed = actual["after"] == check.expected
                    else:
                        if check.row_count and actual not in ("zero", "one", "multiple"):
                            raise ValueError("Invalid row cardinality evidence")
                        passed = matches(check.expected, actual, check.match)
                elif check.response_contract is not None:
                    if artifact["method"] != "GET" or artifact["path"] != check.path:
                        raise ValueError("Evidence does not match the approved HTTP check")
                    documented = actual["documented"]
                    if (documented["schema"] is None) != (check.response_contract.media_type is None):
                        raise ValueError("Documented representation does not match the approved contract")
                    violation = response_violation(check, actual)
                    if not violation and not check.status_only and actual.get("value_state") == "missing":
                        violation = {"code": "configured_field_missing", "path": check.field}
                    passed = not violation and (check.status_only or matches(check.expected, actual["value"], check.match))
                    actual = {key: value for key, value in actual.items() if key != "violation"}
                    if violation:
                        actual["violation"] = violation
                else:
                    passed = actual["status"] == check.status and (
                        check.status_only or matches(check.expected, actual["value"], check.match))
                    actual = {key: actual[key] for key in ("status", "value") if key in actual}
            else:
                raise ValueError("Unexpected assertion evidence")
            result[key] = "PASS" if passed else "FAIL"
            actuals[key] = actual
        except (TypeError, KeyError, ValueError, OSError):
            result[key] = "UNSUPPORTED_VERDICT"
    return result, actuals


def backed_removal(folder, report):
    if folder is None:
        return False
    details = report.get("cleanup", {}).get("application_data", {})
    ref = details.get("evidence")
    if not isinstance(ref, str) or not ref.startswith("api_evidence/"):
        return False
    path = (folder / ref).resolve()
    if not path.is_relative_to(folder) or not path.is_file():
        return False
    evidence = load(path)
    records = evidence.get("records", [])
    return (details.get("outcome") == evidence.get("outcome") == "REMOVED"
            and details.get("removal_verified") is True and bool(records)
            and all(row.get("outcome") == "REMOVED" and row.get("after_status") == 404 for row in records))


def backed_reload(folder, report, step):
    if folder is None:
        return False
    trace = folder / "tool_events.jsonl"
    if not trace.resolve().is_relative_to(folder) or not trace.is_file():
        return False
    assertion = next((row for row in report.get("assertions", []) if row["rule_id"] == step), {})
    check = assertion.get("action_id", "")
    return bool(re.fullmatch(r"action_[0-9]{4,}", check)) and any(
        event["proposal"].get("goal_id") == step
        and event["proposal"].get("tool") == "reload"
        and event["result"].get("ok") is True
        and re.fullmatch(r"action_[0-9]{4,}", event["result"].get("action_id", ""))
        and int(event["result"]["action_id"].split("_")[-1]) < int(check.split("_")[-1])
        for event in (json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines() if line)
    )


def score(truth, manifest_dir, runs_dir, jobs_dir=None, settings=None):
    """Evaluate all prespecified trials including missing and blocked reports."""
    known = {trial.trial: trial for trial in truth.trials}
    manifests = {}
    for path in sorted(manifest_dir.glob("*.json")):
        entry = load(path)
        if entry.get("trial") not in known:
            raise ValueError("Attempt manifest does not match an evaluator trial")
        trial = entry["trial"]
        if trial in manifests:
            raise ValueError("Assign each attempt a prespecified unique trial ID")
        if entry["mode"] != known[trial].mode:
            raise ValueError("Attempt mode differs from evaluator trial")
        manifests[trial] = entry

    rows = []
    scored_runs = set()
    for trial in truth.trials:
        manifest = manifests.get(trial.trial, {})
        if settings is not None and manifest and manifest.get("status") in {"REPORTED", "STARTED", "RUNNER_ERROR"}:
            job = PublicJob.model_validate(load(jobs_dir / (trial.trial + ".json")))
            recorded = manifest.get("settings") or {}
            if manifest.get("seed") != job.seed or any(recorded.get(key) != value for key, value in settings.items()):
                raise ValueError("Attempt metadata differs from its sealed job or settings")
            if manifest.get("agent_layout") != job.agent_layout:
                raise ValueError("Attempt model context differs from its reviewed job")
        run = manifest.get("run_id", "")
        folder = (runs_dir / run).resolve() if re.fullmatch(r"run_[a-f0-9]{12}", run) else None
        if folder and not folder.is_relative_to(runs_dir.resolve()):
            raise ValueError("Run folder escapes the artifact directory")
        report = load(folder / "report.json") if folder and (folder / "report.json").is_file() else {}
        if report and report["run_id"] != run:
            raise ValueError("Run identifier does not match its manifest")
        if report and settings is not None:
            if run in scored_runs:
                raise ValueError("A sealed report cannot count toward multiple trials")
            scored_runs.add(run)
        observed = backed_assertions(folder, report) if report else {}
        actual = {check["rule_id"]: check.get("actual") for check in report.get("assertions", [])}
        reported_outcomes = dict(observed)
        if report and jobs_dir is not None:
            job = PublicJob.model_validate(load(jobs_dir / (trial.trial + ".json")))
            observed, actual = rescore_observations(job, folder, report, observed)
        reload_verified = backed_reload(folder, report, trial.required_reload_step) if trial.required_reload_step else None
        if reload_verified is False and observed.get(trial.required_reload_step) in {"PASS", "FAIL"}:
            observed[trial.required_reload_step] = "UNSUPPORTED_VERDICT"
        seeded = {key for key, outcome in trial.expected.items() if outcome == "FAIL"}
        detected = {key for key, outcome in observed.items() if outcome == "FAIL"}
        matched = {key for key in detected & seeded
                   if matches(trial.failure_signatures[key].observed, actual[key], trial.failure_signatures[key].match)}
        cleanup_verified = backed_removal(folder, report) if trial.require_verified_removal else None
        complete = (cleanup_verified is not False and reload_verified is not False
                    and all(observed.get(key) == outcome for key, outcome in trial.expected.items())
                    and detected == matched == seeded)
        rows.append({
            "trial": trial.trial, "application": trial.application, "mode": trial.mode, "variant": trial.variant,
            "status": manifest.get("status", "MISSING"), "outcomes": observed, "correct_objective": complete,
            "verdict_discrepancies": {key: reported_outcomes[key] for key, verdict in observed.items()
                                      if reported_outcomes[key] != verdict},
            "true_positives": len(matched), "false_positives": len(detected - matched),
            "seeded_defects": len(seeded), "expected_assertions": len(trial.expected),
            "conclusive_expected_assertions": sum(observed.get(k) in {"PASS", "FAIL"} for k in trial.expected),
            "unverified_assertions": {key: observed.get(key, "MISSING") for key in trial.expected
                                      if observed.get(key) not in {"PASS", "FAIL"}},
            "stop_reason": report.get("stop_reason"),
            "cleanup": report.get("cleanup", {}).get("outcome"), "required_removal_verified": cleanup_verified,
            "required_reload_verified": reload_verified, "elapsed_seconds": manifest.get("elapsed_seconds"),
            "settings": manifest.get("settings"), "usage": report.get("budgets_used", {}),
            "provider_events": provider_counts(folder) if report else {},
        })
    groups = {}
    for mode in ("fixed", "random", "llm", "adaptive"):
        group = [r for r in rows if r["mode"] == mode]
        if group:
            groups[mode] = metrics(group)
            groups[mode]["by_application"] = {
                app: metrics([r for r in group if r["application"] == app]) for app in sorted({r["application"] for r in group})
            }
    return {"trials": rows, "by_mode": groups}


def provider_counts(folder):
    path = folder / "provider_events.jsonl"
    if not path.is_file():
        return {}
    return dict(Counter(str(json.loads(line).get("status", "unknown")) for line in path.read_text(encoding="utf-8").splitlines() if line))


def metrics(rows):
    clean = [r for r in rows if r["variant"] == "clean"]
    tp = sum(r["true_positives"] for r in rows)
    fp = sum(r["false_positives"] for r in rows)
    defects = sum(r["seeded_defects"] for r in rows)
    successes = sum(r["correct_objective"] for r in clean)
    expected = sum(r["expected_assertions"] for r in rows)
    covered = sum(r["conclusive_expected_assertions"] for r in rows)
    return {
        "trials": len(rows), "clean_attempts": len(clean), "clean_successes": successes,
        "clean_completion": successes / len(clean) if clean else None, "true_positives": tp,
        "false_positives": fp, "seeded_defects": defects, "defect_recall": tp / defects if defects else None,
        "defect_precision": tp / (tp + fp) if tp + fp else None,
        "expected_assertions": expected, "conclusive_expected_assertions": covered,
        "assertion_coverage": covered / expected if expected else None,
        "unverified_assertion_counts": dict(Counter(
            outcome for row in rows for outcome in row["unverified_assertions"].values())),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("job", type=Path)
    run.add_argument("attempt_manifest", type=Path)
    run.add_argument("--seal", type=Path)
    evaluate = commands.add_parser("score")
    evaluate.add_argument("truth", type=Path)
    evaluate.add_argument("manifests", type=Path)
    evaluate.add_argument("runs", type=Path)
    evaluate.add_argument("output", type=Path)
    evaluate.add_argument("--seal", type=Path)
    args = parser.parse_args()
    if args.command == "run":
        cfg = ModelBrowserSettings()
        job = PublicJob.model_validate(load(args.job))
        if job.evaluation_policy and not args.seal:
            raise ValueError("The final evaluation requires an evaluator-approved cohort seal")
        if args.seal:
            from .evaluation_freeze import config_snapshot, verify_job
            chromium = verify_job(args.seal, args.job, Path(__file__).resolve().parents[1], cfg)
            if job.evaluation_policy and load(args.seal).get("policy") != job.evaluation_policy:
                raise ValueError("Job policy does not match the release seal")
            cfg = cfg.model_copy(update={"expected_chromium": chromium})
        settings = config_snapshot(cfg) if args.seal else None
        run_public_job(job, cfg, args.attempt_manifest, settings)
    else:
        if args.output.exists():
            raise ValueError("Use a new output path to preserve previous scores")
        jobs_dir = settings = None
        if args.seal:
            from .evaluation_freeze import hash_file
            receipt = load(args.truth.parent / "sealed-inputs.json")
            if receipt["public_seal"] != hash_file(args.seal) or receipt["truth"] != hash_file(args.truth):
                raise ValueError("Score inputs differ from the evaluator seal")
            jobs_dir = args.seal.parent / "jobs"
            frozen = load(args.seal)
            settings = frozen["configuration"]
            if {path.stem: hash_file(path) for path in jobs_dir.glob("*.json")} != frozen["jobs"]:
                raise ValueError("Scoring jobs differ from the reviewed seal")
        write(args.output, score(GroundTruth.model_validate(load(args.truth)), args.manifests, args.runs, jobs_dir, settings))


if __name__ == "__main__":
    main()
