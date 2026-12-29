"""Exercise experiment plumbing on two disposable pilot sites.

Run from the repository root with the project environment active.
The evaluator parent owns fixture variants and ground truth. Each runner
child receives a public job and isolated fixture URL.
"""
import argparse
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from qa_poc.config import ModelBrowserSettings, model_api_key
from qa_poc.experiments import GroundTruth, PublicJob, load, score, write

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from phase_c_sites import functional_site


@contextmanager
def shop_fixture(heading, *, readiness_signals=False):
    class Shop(BaseHTTPRequestHandler):
        def do_GET(self):
            page = ("<!doctype html><title>Inventory</title><h1>Shop</h1><button id='filter'>Show stock</button>"
                    "<p id='result' role='status'></p><script>")
            if readiness_signals:
                page += """const button=document.getElementById('filter'), result=document.getElementById('result');
                button.onclick=()=>{button.disabled=true;result.setAttribute('aria-busy','true');
                    result.textContent='Loading stock';
                    const terminal=__TERMINAL__;
                    if (terminal) setTimeout(()=>{result.textContent=terminal;button.disabled=false;
                        result.setAttribute('aria-busy','false');}, 220);};""".replace("__TERMINAL__", json.dumps(heading))
            else:
                page += ("document.getElementById('filter').onclick=()=>setTimeout(() => "
                         "document.getElementById('result').textContent=" + json.dumps(heading) + ", 120);")
            page += "</script>"
            data = page.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Shop) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", None, None
        finally:
            server.shutdown()
            thread.join(timeout=5)


def runner_environment(cfg, runs):
    env = dict(os.environ)
    for name in ("GROQ_API_KEY", "LLM_API_KEY", "TEST_DATABASE_URL",
                 "VERIFIER_DATABASE_URL", "STOP_FILE"):
        env.pop(name, None)
    env.update(RUNS_DIR=str(runs), BROWSERS_PATH=str(cfg.browsers_path.resolve()),
               LLM_PROVIDER=cfg.llm_provider, LLM_MODEL=cfg.llm_model,
               LLM_API_KEY=model_api_key(cfg), LLM_BASE_URL=cfg.llm_base_url, BROWSER_HEADLESS="true",
               LLM_REASONING_EFFORT=cfg.llm_reasoning_effort, MAX_ACTIONS=str(cfg.max_actions),
               MAX_SECONDS=str(cfg.max_seconds), MAX_MODEL_TOKENS=str(cfg.max_model_tokens),
               LLM_RATE_LIMIT_RETRIES=str(cfg.llm_rate_limit_retries),
               LLM_MAX_RETRY_WAIT_SECONDS=str(cfg.llm_max_retry_wait_seconds))
    return env


def job_for(trial, mode, url, label, expectation, asynchronous):
    step = {"id": "visible_result", "goal": f"Click {label} and verify the resulting text",
            "expected": expectation, "actions": ["click", "wait", "check"]}
    step["gate"] = ({"field": "status_text", "match": "nonempty"} if asynchronous
                    else {"field": "path", "match": "equals", "value": "/reservation"})
    script = [{"step": "visible_result", "action": "click", "label": label}]
    if asynchronous:
        script.append({"step": "visible_result", "action": "wait"})
    script.append({"step": "visible_result", "action": "check"})
    return PublicJob.model_validate({
        "trial": trial, "mode": mode, "seed": 11, "fixed": script if mode == "fixed" else [],
        "launch": {"approved": True, "plan": {"request": {"target": {"url": url},
            "objective": {"description": step["goal"], "expected_outcomes": [expectation]}}, "steps": [step]}},
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--include-adaptive", action="store_true")
    parser.add_argument("--include-live", action="store_true")
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True)
    public = root / "runner"
    private = root / "evaluator"
    public.mkdir()
    private.mkdir()
    runs = public / "runs"
    attempts = public / "attempts"
    attempts.mkdir()
    cfg = ModelBrowserSettings()
    modes = ("fixed", "random", "llm") if args.include_live else ("fixed", "random")
    if args.include_adaptive:
        modes += ("adaptive",)
    specs = (
        ("library", "Reserve a book", "Book reservation", "Reservation unavailable",
         lambda heading: functional_site("library", reservation_heading=heading), False),
        ("shop", "Show stock", "In stock products", "Stock status unavailable", shop_fixture, True),
    )
    cases = [(spec, seeded, mode) for spec in specs for seeded in (False, True) for mode in modes]
    truth = GroundTruth.model_validate({"trials": [
        {"trial": f"qa-{i:03d}", "application": spec[0], "mode": mode,
         "variant": "seeded" if seeded else "clean", "expected": {"visible_result": "FAIL" if seeded else "PASS"},
         "failure_signatures": {"visible_result": {"observed": spec[3], "match": "contains"}} if seeded else {}}
        for i, (spec, seeded, mode) in enumerate(cases, 1)
    ]})
    write(private / "ground-truth.json", truth.model_dump(mode="json"))
    for (spec, seeded, mode), oracle in zip(cases, truth.trials):
        _, label, expect, defect, fixture, delayed = spec
        trial = oracle.trial
        with fixture(defect if seeded else expect) as (url, _, _):
            path = public / (trial + ".json")
            job = job_for(trial, mode, url, label, expect, delayed)
            write(path, job.model_dump(mode="json"))
            attempt = attempts / (trial + ".json")
            try:
                proc = subprocess.run([sys.executable, "-m", "qa_poc.experiments", "run", str(path), str(attempt)],
                                      cwd=public, env=runner_environment(cfg, runs),
                                      timeout=cfg.max_seconds + 60, check=False)
                code = proc.returncode
            except subprocess.TimeoutExpired:
                code = "timeout"
            if attempt.is_file():
                row = load(attempt)
                row["process_exit"] = code
                write(attempt, row)
    write(private / "score.json", score(truth, attempts, runs))
    print(f"Pilot score: {private / 'score.json'}")


if __name__ == "__main__":
    main()
