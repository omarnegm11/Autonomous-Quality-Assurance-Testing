"""Run matched generic browser strategies on provisioned loopback benchmark sites."""
import argparse
import csv
import json
import os
from collections import Counter
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values

from qa_poc.config import ModelBrowserSettings
from qa_poc.dashboard_workflows import BrowserLaunch
from qa_poc.experiments import (FixedAction, PublicJob, backed_assertions, selection, load, write,
                               rescore_observations)
from qa_poc.browser_workflow import run_reviewed_workflow

BASE = Path("testing-benchmark")


def trial(row, cfg, mode, controls, seed, sources, history):
    case = row["case_id"]
    plan = load(BASE / row["plan_json"])
    url = plan["request"]["target"]["url"]
    if urlsplit(url).hostname != "127.0.0.1":
        raise ValueError("Benchmark accepts only local targets")
    try:
        with httpx.Client(timeout=12, trust_env=False, follow_redirects=False) as client:
            client.get(url).raise_for_status()
    except httpx.HTTPStatusError as exc:
        if not exc.response.is_redirect:
            return {"status": "SETUP_BLOCKED", "setup": f"Target HTTP {exc.response.status_code}"}
    except httpx.RequestError as exc:
        return {"status": "SETUP_BLOCKED", "setup": type(exc).__name__}
    if not plan.get("requirements"):
        plan["requirements"] = [{"id": step["id"], "outcome_index": i, "check_ids": [step["id"]]}
                                for i, step in enumerate(plan["steps"])]
    profile = load(BASE / row["verification_json"]) if row["verification_json"] else None
    if case in sources:
        profile = {**(profile or {}), "source": sources[case]}
    if profile:
        plan["requirements"][-1]["check_ids"].extend(check["id"] for check in profile.get("checks", []))
    refs = load(BASE / row["credentials_json"]) if row["credentials_json"] else {}
    # The fixture catalog uses QA_BENCH names. Respect the dashboard's separate namespaces.
    for mappings in refs.values():
        for key, name in mappings.items():
            alias = name.replace("QA_BENCH_", "QA_BROWSER_BENCH_")
            if not os.environ.get(name):
                return {"status": "SETUP_BLOCKED", "setup": f"Missing {name}"}
            os.environ[alias] = os.environ[name]
            mappings[key] = alias
    if profile and profile.get("database_url_env"):
        name = profile["database_url_env"]
        alias = name.replace("QA_BENCH_", "QA_VERIFIER_BENCH_")
        if not os.environ.get(name):
            return {"status": "SETUP_BLOCKED", "setup": f"Missing {name}"}
        os.environ[alias] = os.environ[name]
        profile["database_url_env"] = alias
    launch = BrowserLaunch(plan=plan, approved=True, credentials=refs, verification=profile)
    script = []
    if mode == "fixed":
        for step in plan["steps"]:
            key = step["id"]
            operations = controls.get(case, {}).get(key, [])
            if not operations and (key == "next_slide" or refs) and step["actions"] != ["check"]:
                raise ValueError("Reviewed controls required for interactive steps")
            if not operations and "reload" in step["actions"]:
                operations = [["reload"]]
            for action, *args in operations:
                label = args[0] if args else ""
                role = {"submit": "button", "fill": "textbox", "click": "link"}.get(action, "")
                if key == "next_slide":
                    role = "button"
                policy = step.get("readiness", {})
                approved_controls = [(item["action"], item.get("control") or {})
                                     for item in policy.get("prerequisites", [])]
                approved_controls.append((policy.get("after_action"), policy.get("after_control") or {}))
                control = next((item for operation, item in approved_controls
                                if operation == action and item.get("name") == label), {})
                script.append(FixedAction(step=key, action=action, role=control.get("role", role), label=label,
                                          form=control.get("form", ""),
                                          data_key=args[1] if len(args) > 1 else ""))
            if not step.get("readiness"):
                script.append(FixedAction(step=key, action="check"))
    layout = "specialists" if mode == "llm" and history is not None else None
    job = PublicJob(trial=case, launch=launch, mode=mode, fixed=script, seed=seed, agent_layout=layout)
    result, folder = run_reviewed_workflow(cfg, launch.plan, credentials=launch.resolve_credentials(),
                                            verification=launch.verification, agent_layout=layout,
                                            **selection(launch.plan, mode, script, seed))
    checks, _ = rescore_observations(job, folder, result, backed_assertions(folder, result))
    issues = result.get("issues", [])
    provider = any(issue["category"] == "provider" for issue in issues)
    stopping_issue = result.get("stopping_issue") or {}
    status = "EXECUTED"
    if provider:
        status = "PROVIDER_BLOCKED"
    elif stopping_issue.get("category") == "configuration_environment":
        status = "SETUP_BLOCKED"
    return dict(status=status, run_id=result["run_id"],
                checks=checks, cleanup=result["cleanup"]["outcome"], budgets=result["budgets_used"],
                stop=result["stop_reason"], issues=issues,
                candidates=len(result.get("bug_candidates", [])),
                replay_confirmed=sum(item["reproduction_outcome"] == "REPRODUCED"
                                     for item in result.get("bug_candidates", [])),
                confirmed_locations=sum(item["root_cause_status"] == "CONFIRMED"
                                        for item in result.get("bug_candidates", [])))


def run(row, output, cfg, mode, repetition, controls, sources, history):
    case = row["case_id"]
    path = output / f"{case}-{mode}-{repetition}.json"
    settings = dict(model=cfg.llm_model, max_actions=cfg.max_actions, max_seconds=cfg.max_seconds,
                    max_tokens=cfg.max_model_tokens, history=history)
    if path.exists():
        previous = load(path)
        if any(previous.get(key) != value for key, value in settings.items()):
            raise ValueError(f"{path.name} uses different settings. Use a new output directory.")
        return previous
    record = dict(case=case, strategy=mode, repetition=repetition, seed=10 + repetition,
                  site=row["site_id"], fixture=row["fixture"], **settings)
    start = monotonic()
    try:
        record.update(trial(row, cfg, mode, controls, record["seed"], sources, history))
    except Exception as error:
        record.update(status="RUNNER_ERROR", error=type(error).__name__)
    record["seconds"] = round(monotonic()-start, 2)
    write(path,record)
    print(path.stem, record["status"], record.get("checks", record.get("setup", record.get("error"))), flush=True)
    return record


def summarize(output, records, modes):
    with (output / "trials.csv").open("w", newline="", encoding="utf-8") as stream:
        fields = ["case", "site", "fixture", "strategy", "repetition", "seed", "model", "status", "run_id",
                  "seconds", "checks", "setup", "error", "stop", "actions", "model_tokens", "cleanup", "history",
                  "candidates", "replay_confirmed", "confirmed_locations"]
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in records:
            writer.writerow({**row, **row.get("budgets", {}), "checks": json.dumps(row.get("checks", {}))})
    with (output / "summary.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["strategy", "scheduled", "executed", "setup_blocked", "provider_blocked", "runner_error",
                         "clean_trials_executed", "clean_workflows_verified", "conclusive_assertions",
                         "assertions_observed", "clean_bug_candidates", "confirmed_replays", "confirmed_locations"])
        for mode in modes:
            rows = [row for row in records if row["strategy"] == mode]
            counts = Counter(row["status"] for row in rows)
            checks = [outcome for row in rows for outcome in row.get("checks", {}).values()]
            verified = sum(row["status"] == "EXECUTED" and row["fixture"] == "clean"
                           and bool(row.get("checks")) and all(value == "PASS" for value in row["checks"].values())
                           for row in rows)
            clean = [row for row in rows if row["fixture"] == "clean"]
            writer.writerow([mode, len(rows), counts["EXECUTED"], counts["SETUP_BLOCKED"],
                             counts["PROVIDER_BLOCKED"], counts["RUNNER_ERROR"],
                             sum(row["status"] == "EXECUTED" for row in clean), verified,
                             sum(value in {"PASS", "FAIL"} for value in checks), len(checks),
                             sum(row.get("candidates", 0) for row in clean),
                             sum(row.get("replay_confirmed", 0) for row in rows),
                             sum(row.get("confirmed_locations", 0) for row in rows)])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("sites", nargs="+")
    parser.add_argument("--controls", type=Path, required=True)
    parser.add_argument("--source-profiles", type=Path, help="Reviewed source bindings keyed by case ID")
    parser.add_argument("--history", choices=["on", "off"], help="Use the specialist layout with or without history")
    parser.add_argument("--approve", action="store_true", required=True)
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--modes", nargs="+", default=["fixed", "random", "llm"],
                        choices=["fixed", "random", "llm", "adaptive"])
    args = parser.parse_args()
    with (BASE / "test-scenarios.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    unknown = set(args.sites) - {row["site_id"] for row in rows}
    if unknown or args.repeat < 1:
        parser.error(f"Use catalog site IDs and a positive repetition count. Unknown sites: {sorted(unknown)}")
    args.output.mkdir(parents=True, exist_ok=True)
    local = dotenv_values(".env", interpolate=False)
    model = os.environ.get("LLM_MODEL") or local.get("LLM_MODEL") or "openai/gpt-oss-120b"
    effort = os.environ.get("LLM_REASONING_EFFORT") or local.get("LLM_REASONING_EFFORT") or "low"
    cfg = ModelBrowserSettings(runs_dir=args.output.resolve() / "runs", max_seconds=120, max_actions=24,
                               llm_model=model, llm_reasoning_effort=effort, llm_history_enabled=args.history != "off",
                               max_model_tokens=20000, llm_rate_limit_retries=1)
    controls = load(args.controls)
    sources = load(args.source_profiles) if args.source_profiles else {}
    records = []
    for rep in range(1, args.repeat + 1):
        for row in rows:
            if row["site_id"] in args.sites:
                for mode in args.modes:
                    records.append(run(row, args.output, cfg, mode, rep, controls, sources, args.history))
    summarize(args.output, records, args.modes)
