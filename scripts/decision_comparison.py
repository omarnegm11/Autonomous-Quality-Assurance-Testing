"""Run matched history, prompt and adaptive ranking comparisons on a local fixture."""
import argparse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import monotonic

from qa_poc.browser_workflow import OPERATOR, run_reviewed_workflow
from qa_poc.config import ModelBrowserSettings, model_api_key
from qa_poc.experiments import AdaptiveChooser, write
from qa_poc.schemas import now
from qa_poc.workflow_contracts import ReviewedWorkflow


PROMPT_CHANGE = "\nAfter opening the records page, reload before verification when the reviewed trigger requires it."
ARMS = {"model_reference": None, "history_on": "model_reference", "prompt_change": "model_reference",
        "ranking_reference": None, "label_overlap_off": "ranking_reference"}
METRICS = {"correct_verdicts": "trials", "conclusive_verdicts": "trials", "provider_stops": "trials",
           "seconds": "seconds", "actions": "actions", "model_tokens": "tokens"}


class FixtureServer(ThreadingHTTPServer):
    request_queue_size = 64


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


def reviewed_plan(url):
    return ReviewedWorkflow.model_validate({
        "request": {"target": {"url": url}, "objective": {"description": "Verify the records heading after reload",
            "expected_outcomes": ["Catalog records"]}},
        "requirements": [{"id": "records_available", "outcome_index": 0, "check_ids": ["records"]}],
        "steps": [{"id": "records", "goal": "Open catalog records and reload", "expected": "Catalog records",
            "match": "equals", "text_region": "h1", "actions": ["click", "reload", "check"], "readiness": {
                "prerequisites": [{"action": "click", "control": {"name": "Catalog records", "role": "link"}}],
                "after_action": "reload", "conditions": [{"kind": "location", "path": "/records.html"}],
            }}],
    })


def measure(rows, reference):
    result = {}
    for key, unit in METRICS.items():
        value = sum(row[key] for row in rows)
        result[key] = {"value": value, "unit": unit, "sample_size": len(rows)}
        if reference:
            baseline = sum(row[key] for row in reference)
            result[key].update(reference=baseline, change=value - baseline)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--repeat", type=int, default=2)
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    cfg = ModelBrowserSettings(runs_dir=args.output / "runs", max_actions=16, max_seconds=75,
                               max_model_tokens=14000, llm_rate_limit_retries=1)
    if not model_api_key(cfg):
        parser.error("Configure the model credential before running the live comparisons")
    args.output.mkdir(parents=True)
    source = args.output / "fixture"
    source.mkdir()
    (source / "index.html").write_text('<!doctype html><a href="/help.html">Help</a> '
        '<a href="/records.html">Catalog records</a>', encoding="utf-8")
    (source / "help.html").write_text('<!doctype html><h1>Help</h1>', encoding="utf-8")
    summary = {"started": now(), "provider": cfg.llm_provider, "model": cfg.llm_model,
               "settings": {"max_actions": cfg.max_actions, "max_seconds": cfg.max_seconds,
                            "max_model_tokens": cfg.max_model_tokens, "browser_locale": cfg.browser_locale},
               "prompt_change": PROMPT_CHANGE.strip(), "arms": ARMS, "trials": []}
    with FixtureServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(source))) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            plan = reviewed_plan(f"http://127.0.0.1:{server.server_port}/")
            for arm in ARMS:
                for repetition in range(1, args.repeat + 1):
                    for variant, heading, expected in (("clean", "Catalog records", "PASS"),
                                                       ("changed", "Catalog unavailable", "FAIL")):
                        (source / "records.html").write_text(f"<!doctype html><h1>{heading}</h1>", encoding="utf-8")
                        started = monotonic()
                        if arm in {"ranking_reference", "label_overlap_off"}:
                            options = {"chooser": AdaptiveChooser(label_overlap=arm == "ranking_reference"),
                                       "selection_label": "browser_adaptive"}
                        else:
                            options = {"agent_layout": "specialists",
                                       "operator_prompt": OPERATOR + (PROMPT_CHANGE if arm == "prompt_change" else "")}
                        settings = cfg.model_copy(update={"llm_history_enabled": arm == "history_on"})
                        report, folder = run_reviewed_workflow(settings, plan, **options)
                        outcome = report["objective_outcome"]
                        summary["trials"].append({"arm": arm, "variant": variant, "repetition": repetition,
                            "expected": expected, "outcome": outcome, "report": str(folder / "report.json"),
                            "correct_verdicts": int(outcome == expected),
                            "conclusive_verdicts": int(outcome in {"PASS", "FAIL"}),
                            "provider_stops": int((report.get("stopping_issue") or {}).get("category") == "provider"),
                            "seconds": round(monotonic() - started, 3), "actions": report["budgets_used"]["actions"],
                            "model_tokens": report["budgets_used"]["model_tokens"]})
                        write(args.output / "comparison.json", summary)
        finally:
            server.shutdown()
            thread.join()
    by_arm = {arm: [row for row in summary["trials"] if row["arm"] == arm] for arm in ARMS}
    summary["metrics"] = {arm: measure(by_arm[arm], by_arm[reference] if reference else None)
                          for arm, reference in ARMS.items()}
    write(args.output / "comparison.json", summary)


if __name__ == "__main__":
    main()
