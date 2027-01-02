"""Replay the existing shell workflow before and after adding the TodoMVC task lifecycle."""
import argparse
import base64
from functools import partial
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import tarfile
from threading import Thread
from time import monotonic
from urllib.request import urlopen

from playwright.sync_api import sync_playwright, expect

from qa_poc.browser_workflow import run_reviewed_workflow
from qa_poc.config import ModelBrowserSettings
from qa_poc.experiments import FixedAction, FixedChooser, write as save
from qa_poc.schemas import now
from qa_poc.workflow_contracts import ReviewedWorkflow

REVISION = "ff43b02e59dfa604386bb382034b2cd07c2bcd8a"
BASE = f"https://raw.githubusercontent.com/tastejs/todomvc/{REVISION}/examples/javascript-es5/"
SHELL_PLAN = Path("testing-benchmark/workflows/todomvc-shell.plan.json")
SHELL_ACTIONS = (("shell", "navigate"), ("shell", "check"), ("heading", "reload"), ("heading", "check"))
LIFECYCLE_ACTION_TIMEOUT_MS = 5000


def fetch(url):
    with urlopen(url, timeout=40) as response:
        return response.read()


def prepare(root):
    root.mkdir(parents=True, exist_ok=True)
    files = ["index.html", "package-lock.json"]
    files.extend(f"src/{name}.js" for name in ("helpers", "store", "model", "template", "view", "controller", "app"))
    for name in files:
        path = root / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(fetch(BASE + name))
    packages = json.loads((root / "package-lock.json").read_bytes())["packages"]
    for package, assets in {"todomvc-common": ["base.css", "base.js"], "todomvc-app-css": ["index.css"]}.items():
        folder = "node_modules/" + package
        entry = packages[folder]
        archive = fetch(entry["resolved"])
        algorithm, expected = entry["integrity"].split("-", 1)
        if hashlib.new(algorithm, archive).digest() != base64.b64decode(expected):
            raise ValueError("Dependency integrity mismatch")
        (root / folder).mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
            for asset in assets:
                (root / folder / asset).write_bytes(bundle.extractfile("package/" + asset).read())


def shell(cfg, url):
    raw = json.loads(SHELL_PLAN.read_bytes())
    raw["request"]["target"]["url"] = url
    plan = ReviewedWorkflow.model_validate(raw)
    actions = [FixedAction(step=step, action=action) for step, action in SHELL_ACTIONS]
    report, folder = run_reviewed_workflow(cfg, plan, chooser=FixedChooser(actions), selection_label="browser_fixed")
    return dict(workflow="shell", report=str(folder / "report.json"),
                checks={c["rule_id"]: c["outcome"] for c in report["assertions"]})


def lifecycle(cfg, url):
    result = dict(workflow="lifecycle", checks={}, observations=[])
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(cfg.browsers_path.resolve())
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium", headless=cfg.browser_headless)
        result["chromium_version"] = browser.version
        if cfg.expected_chromium and browser.version != cfg.expected_chromium:
            raise ValueError("Chromium version differs from the regression settings")
        context = browser.new_context(accept_downloads=False, service_workers="block", locale=cfg.browser_locale)
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(url) else route.abort())
        page = context.new_page()
        page.set_default_timeout(LIFECYCLE_ACTION_TIMEOUT_MS)
        title = "Local regression fixture"
        items = page.locator(".todo-list li")
        def verify(name, expected):
            visible = items.locator("label").all_text_contents()
            done = items.locator(".toggle:checked").count()
            observed = dict(titles=visible, completed=done)
            screenshot = cfg.runs_dir / f"{name}.png"
            result["observations"].append(dict(step=name, expected=expected, observed=observed,
                                               screenshot=str(screenshot)))
            result["checks"][name] = "PASS" if observed == expected else "FAIL"
            page.screenshot(path=str(screenshot))
        try:
            page.goto(url)
            field = page.locator(".new-todo")
            field.fill(title)
            field.press("Enter")
            expect(items).to_have_count(1)
            verify("created", dict(titles=[title], completed=0))
            items.locator(".toggle").check()
            verify("completed", dict(titles=[title], completed=1))
            page.locator(".clear-completed").click()
            verify("cleared", dict(titles=[], completed=0))
            # The pinned ES5 Store uses page-scoped MemoryStorage.
            field.fill("Reset fixture")
            field.press("Enter")
            expect(items).to_have_count(1)
            page.reload()
            verify("reload_reset", dict(titles=[], completed=0))
        except Exception as error:
            result["checks"]["execution"] = "BLOCKED"
            result["error"] = type(error).__name__
        finally:
            context.close()
            browser.close()
    return result


WORKFLOW_SETS = {"v1": (shell,), "v2": (lifecycle, shell)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--source-root", type=Path, help="Use an existing copy of the pinned ES5 example")
    parser.add_argument("--repeat", type=int, default=1, help="Repeat each versioned workflow set")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    if args.source_root and args.prepare:
        parser.error("Use either --source-root or --prepare")
    root = args.source_root or Path(".local/todomvc") / REVISION
    if args.prepare:
        prepare(root)
    if not (root / "index.html").exists():
        parser.error("Use --prepare to fetch the pinned example")
    args.output.mkdir(parents=True)
    cfg = ModelBrowserSettings(runs_dir=args.output, max_seconds=40, max_actions=15)
    summary = dict(revision=REVISION, started=now(), source=BASE, versions={},
                   settings=dict(channel="chromium", locale=cfg.browser_locale, headless=cfg.browser_headless,
                                 expected_chromium=cfg.expected_chromium or None, fresh_context_per_workflow=True,
                                 shell_plan_sha256=hashlib.sha256(SHELL_PLAN.read_bytes()).hexdigest(),
                                 shell_actions=SHELL_ACTIONS, shell_max_seconds=cfg.max_seconds,
                                 shell_max_actions=cfg.max_actions, lifecycle_action_timeout_ms=LIFECYCLE_ACTION_TIMEOUT_MS),
                   files={str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in root.rglob("*") if p.is_file()})
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(root))) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/"
        try:
            for version, workflows in WORKFLOW_SETS.items():
                rows = []
                names = [workflow.__name__ for workflow in workflows]
                for repetition in range(1, args.repeat + 1):
                    trial_dir = args.output / version / f"run-{repetition:02d}"
                    trial_dir.mkdir(parents=True)
                    trial_cfg = cfg.model_copy(update={"runs_dir": trial_dir})
                    for workflow in workflows:
                        started = monotonic()
                        row = workflow(trial_cfg, url)
                        rows.append({**row, "repetition": repetition, "seconds": round(monotonic() - started, 3)})
                conclusive = [row["workflow"] for row in rows if row["checks"]
                              and set(row["checks"].values()) <= {"PASS", "FAIL"}]
                summary["versions"][version] = dict(workflows=names, repetitions=args.repeat, eligible=len(names),
                    covered=sum(conclusive.count(name) == args.repeat for name in names),
                    conclusive_trials=len(conclusive), trials=rows)
                save(args.output / "results.json", summary)
        finally:
            server.shutdown()
    if any(set(row["checks"].values()) != {"PASS"} for v in summary["versions"].values() for row in v["trials"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
