"""Run matched generic browser strategies on provisioned loopback benchmark sites."""
import argparse
import csv
import json
import os
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from qa_poc.config import ModelBrowserSettings
from qa_poc.dashboard_workflows import BrowserLaunch
from qa_poc.experiments import FixedAction, selection, load, write
from qa_poc.browser_workflow import run_reviewed_workflow

BASE = Path("testing-benchmark")


def run(row, output, cfg, mode, repetition, controls, wait_for_intro=False, qualify_roles=True):
    case = row["case_id"]
    path = output / f"{case}-{mode}-{repetition}.json"
    if path.exists():
        return
    plan = load(BASE / row["plan_json"])
    if urlsplit(plan["request"]["target"]["url"]).hostname != "127.0.0.1":
        raise ValueError("Benchmark accepts only local targets")
    if case == "reveal-next":
        if wait_for_intro:
            plan["steps"][0]["gate"] = {"field": "visible_text", "match": "nonempty"}
        # The pinned theme renders the heading with CSS text-transform: uppercase.
        plan["request"]["objective"]["expected_outcomes"][0] = plan["steps"][0]["expected"] = "THE HTML PRESENTATION FRAMEWORK"
    plan["requirements"] = [{"id": step["id"], "outcome_index": i, "check_ids": [step["id"]]}
                            for i, step in enumerate(plan["steps"])]
    profile = load(BASE / row["verification_json"]) if row["verification_json"] else None
    if profile:
        plan["requirements"][-1]["check_ids"].extend(check["id"] for check in profile.get("checks", []))
    refs = load(BASE / row["credentials_json"]) if row["credentials_json"] else {}
    # The fixture catalog uses QA_BENCH names. Respect the dashboard's separate namespaces.
    for mappings in refs.values():
        for key, name in mappings.items():
            alias = name.replace("QA_BENCH_", "QA_BROWSER_BENCH_")
            os.environ[alias] = os.environ[name]
            mappings[key] = alias
    if profile and profile.get("database_url_env"):
        name = profile["database_url_env"]
        alias = name.replace("QA_BENCH_", "QA_VERIFIER_BENCH_")
        os.environ[alias] = os.environ[name]
        profile["database_url_env"] = alias
    launch = BrowserLaunch(plan=plan, approved=True, credentials=refs, verification=profile)
    script = []
    if mode == "fixed":
        for step in plan["steps"]:
            key = step["id"]
            operations = controls.get(case, {}).get(key, [])
            if not operations and (key == "next_slide" or refs):
                raise ValueError("Reviewed controls required for interactive steps")
            if not operations and "reload" in step["actions"]:
                operations = [["reload"]]
            for action, *args in operations:
                script.append(FixedAction(step=key, action=action, role={"submit":"button","fill":"textbox"}.get(action, "") if qualify_roles else "", label=args[0] if args else "",
                                          data_key=args[1] if len(args)>1 else ""))
            script.append(FixedAction(step=key, action="check"))
    record = dict(case=case, strategy=mode, repetition=repetition, seed=10+repetition,
                  model=cfg.llm_model, max_actions=cfg.max_actions, max_seconds=cfg.max_seconds,
                  max_tokens=cfg.max_model_tokens)
    start = monotonic()
    try:
        result, folder = run_reviewed_workflow(cfg, launch.plan, credentials=launch.resolve_credentials(),
             verification=launch.verification, **selection(launch.plan, mode, script, record["seed"]))
        record.update(run_id=result["run_id"], checks={a["rule_id"]:a["outcome"] for a in result["assertions"]},
                      cleanup=result["cleanup"]["outcome"], budgets=result["budgets_used"],
                      stop=result["stop_reason"])
    except Exception as e:
        record.update(error=type(e).__name__)
    record["seconds"] = round(monotonic()-start, 2)
    write(path,record)
    print(path.stem,record.get("checks",record.get("error")),flush=True)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("sites", nargs="+")
    parser.add_argument("--controls", type=Path, required=True)
    parser.add_argument("--wait-for-intro",action="store_true",help="Diagnostic reveal.js readiness gate")
    parser.add_argument("--label-only",action="store_true",help="Reproduce original fixed selector ambiguity")
    parser.add_argument("--approve", action="store_true",required=True)
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--modes",nargs="+",default=["fixed","random","llm"],choices=["fixed","random","llm","adaptive"])
    args=parser.parse_args()
    args.output.mkdir(parents=True,exist_ok=True)
    cfg=ModelBrowserSettings(runs_dir=args.output/"runs", max_seconds=120, max_actions=24,
                             max_model_tokens=20000, llm_rate_limit_retries=1)
    controls=load(args.controls)
    rows=list(csv.DictReader((BASE/"test-scenarios.csv").open()))
    for rep in range(1,args.repeat+1):
        for mode in args.modes:
            for row in rows:
                if row["site_id"] in args.sites:
                    run(row,args.output,cfg,mode,rep,controls,args.wait_for_intro,not args.label_only)
