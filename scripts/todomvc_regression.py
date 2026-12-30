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
from qa_poc.experiments import FixedAction, FixedChooser
from qa_poc.schemas import now
from qa_poc.workflow_contracts import ReviewedWorkflow
from qa_poc.experiments import write as save

REVISION = "ff43b02e59dfa604386bb382034b2cd07c2bcd8a"
BASE = f"https://raw.githubusercontent.com/tastejs/todomvc/{REVISION}/examples/javascript-es5/"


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
    raw = json.loads(Path("testing-benchmark/workflows/todomvc-shell.plan.json").read_bytes())
    raw["request"]["target"]["url"] = url
    plan = ReviewedWorkflow.model_validate(raw)
    actions = [FixedAction(step=step, action=action) for step, action in
               [("shell", "navigate"), ("shell", "check"), ("heading", "reload"), ("heading", "check")]]
    report, folder = run_reviewed_workflow(cfg, plan, chooser=FixedChooser(actions), selection_label="browser_fixed")
    return dict(workflow="shell", report=str(folder / "report.json"),
                checks={c["rule_id"]: c["outcome"] for c in report["assertions"]})


def lifecycle(cfg, url):
    result = dict(workflow="lifecycle", checks={}, observations=[])
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(cfg.browsers_path.resolve())
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium", headless=True)
        context = browser.new_context(service_workers="block")
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(url) else route.abort())
        page = context.new_page()
        page.set_default_timeout(5000)
        title = "Local regression fixture"
        items = page.locator(".todo-list li")
        def verify(name, expected):
            visible = items.locator("label").all_text_contents()
            done = items.locator(".toggle:checked").count()
            observed = dict(titles=visible, completed=done)
            result["observations"].append(dict(step=name, expected=expected, observed=observed))
            result["checks"][name] = "PASS" if observed == expected else "FAIL"
            page.screenshot(path=str(cfg.runs_dir / (name + ".png")))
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--source-root", type=Path, help="Use an existing copy of the pinned ES5 example")
    args = parser.parse_args()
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
                   files={str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in root.rglob("*") if p.is_file()})
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(root))) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/"
        try:
            for version, workflows in [("v1", [shell]), ("v2", [lifecycle, shell])]:
                rows = []
                for workflow in workflows:
                    started = monotonic()
                    row = workflow(cfg, url)
                    row["seconds"] = round(monotonic() - started, 3)
                    rows.append(row)
                covered = sum(bool(r["checks"]) and set(r["checks"].values()) <= {"PASS", "FAIL"} for r in rows)
                summary["versions"][version] = dict(eligible=len(rows), covered=covered, trials=rows)
                save(args.output / "results.json", summary)
        finally:
            server.shutdown()
    if any(set(row["checks"].values()) != {"PASS"} for v in summary["versions"].values() for row in v["trials"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
