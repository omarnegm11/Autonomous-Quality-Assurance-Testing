import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from .config import BrowserSettings, ModelBrowserSettings, model_api_key


def run_exit_code(result):
    if (result["cleanup"]["outcome"] != "PASS"
            or result["stop_reason"].startswith("Setup/run blocked")
            or any(check["outcome"] in ("BLOCKED", "INCONCLUSIVE") for check in result["assertions"])):
        return 2
    return int(any(check["outcome"] == "FAIL" for check in result["assertions"]))


def main():
    parser = argparse.ArgumentParser(description="QA Studio for reviewed website workflows")
    commands = parser.add_subparsers(dest="command", required=True)
    observe = commands.add_parser("observe", help="Run a browser-only observation and title assertion")
    observe.add_argument("--url", required=True)
    observe.add_argument("--objective", required=True)
    observe.add_argument("--expect-title", required=True)
    draft = commands.add_parser("plan-browser", help="Generate a browser plan for review")
    draft.add_argument("request", type=Path)
    draft.add_argument("output", type=Path)
    execute_browser = commands.add_parser("run-browser", aliases=["run", "evaluate"], help="Execute a reviewed browser plan")
    execute_browser.add_argument("plan", type=Path)
    execute_browser.add_argument("--approve", action="store_true", required=True,
                                 help="Confirm that the plan and test target have been reviewed")
    execute_browser.add_argument("--credentials", type=Path,
                                 help="Optional JSON mapping session names to username/password environment variable names")
    execute_browser.add_argument("--verification", type=Path, help="Optional reviewed API, database, replay and cleanup profile")
    execute_browser.add_argument("--mode", choices=["llm", "adaptive", "fixed", "random"], default="llm")
    execute_browser.add_argument("--fixed", type=Path, help="Reviewed JSON array of fixed actions")
    execute_browser.add_argument("--seed", type=int, default=7)
    execute_browser.add_argument("--repeats", type=int, default=1)
    execute_browser.add_argument("--headed", action="store_true")
    commands.add_parser("doctor")
    dashboard = commands.add_parser("dashboard", help="Open the local QA control dashboard")
    dashboard.add_argument("--port", type=int, default=8080)
    view_report = commands.add_parser("report", help="Print the most recent saved report, or select one run")
    view_report.add_argument("--run-id")
    args = parser.parse_args()
    try:
        if args.command == "doctor":
            cfg = ModelBrowserSettings()
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(cfg.browsers_path.resolve())
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                installed = Path(pw.chromium.executable_path).is_file()
            print(json.dumps({"chromium": installed, "model_key_configured": bool(model_api_key(cfg))}))
            raise SystemExit(0 if installed else 1)
        if args.command == "dashboard":
            import uvicorn
            uvicorn.run("qa_poc.dashboard:create_app", factory=True, host="127.0.0.1", port=args.port)
            return
        if args.command == "observe":
            from .browser_adapter import observe_target
            from .contracts import TargetProfile
            result, _ = observe_target(BrowserSettings(), TargetProfile(url=args.url),
                                       args.objective, args.expect_title)
            raise SystemExit(run_exit_code(result))
        if args.command in {"plan-browser", "run-browser", "run", "evaluate"}:
            from .browser_workflow import draft_workflow, run_reviewed_workflow
            from .workflow_contracts import ReviewedWorkflow, WorkflowRequest
            browser_cfg = ModelBrowserSettings()
            if args.command == "plan-browser":
                draft_workflow(browser_cfg, WorkflowRequest.model_validate_json(args.request.read_text(encoding="utf-8")),
                               args.output)
                print(f"Review the plan before execution: {args.output}")
                return
            credentials = {}
            if args.credentials:
                refs = json.loads(args.credentials.read_text(encoding="utf-8"))
                for session, aliases in refs.items():
                    if set(aliases) != {"username", "password"} or any(not os.getenv(name) for name in aliases.values()):
                        raise ValueError("Each credential mapping requires two configured environment variable names")
                    credentials[session] = {alias: os.environ[name] for alias, name in aliases.items()}
            plan = ReviewedWorkflow.model_validate_json(args.plan.read_text(encoding="utf-8"))
            from .deep_contracts import VerificationProfile
            verification = (VerificationProfile.model_validate_json(args.verification.read_text(encoding="utf-8"))
                            if args.verification else None)
            from .experiments import FixedAction, load, selection
            if not 1 <= args.repeats <= 100:
                raise ValueError("Choose between 1 and 100 repetitions")
            if args.headed:
                browser_cfg.browser_headless = False
            fixed = [FixedAction.model_validate(item) for item in load(args.fixed)] if args.fixed else []
            trials = []
            for i in range(args.repeats):
                options = selection(plan, args.mode, fixed, args.seed + i)
                result, folder = run_reviewed_workflow(browser_cfg, plan, credentials=credentials,
                                                        verification=verification, **options)
                trials.append({"report": str(folder / "report.json"), "exit": run_exit_code(result),
                               "seed": args.seed + i if args.mode == "random" else None})
                if result["cleanup"]["outcome"] != "PASS":
                    break
            print(json.dumps(trials, indent=2))
            raise SystemExit(max(row["exit"] for row in trials))
        if args.command == "report":
            from .report_pdf import ensure_pdf
            cfg = BrowserSettings()
            if args.run_id:
                folder = (cfg.runs_dir / args.run_id).resolve()
                if folder.parent != cfg.runs_dir.resolve():
                    raise ValueError("Run ID must name a direct run folder")
                path = folder / "report.json"
            else:
                candidates = list(cfg.runs_dir.glob("run_*/report.json"))
                if not candidates:
                    raise ValueError("No saved reports yet")
                path = max(candidates, key=lambda p: p.stat().st_mtime)
            if not path.is_file():
                raise ValueError("Report not found for the selected run")
            result = json.loads(path.read_text(encoding="utf-8"))
            try:
                pdf = ensure_pdf(path.parent, cfg.browsers_path, result)
            except (OSError, subprocess.SubprocessError):
                raise ValueError("Could not generate the PDF. Check your local Chromium installation.") from None
            print(f"Report: {pdf.resolve()}", flush=True)
            return
    except (ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
