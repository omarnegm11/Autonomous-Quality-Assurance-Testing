"""Loopback-only control plane for the existing QA runners and evidence store."""
import asyncio
from contextlib import asynccontextmanager
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from typing import Literal
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from pydantic_core import PydanticCustomError

from .config import ModelBrowserSettings, model_api_key
from .experiments import FixedAction, selection
from .dashboard_workflows import BrowserLaunch, SessionReferences, resolve_session_accounts
from .deep_contracts import VerificationProfile
from .deep_verification import authentication_prerequisites, compile_reviewed_plan
from .workflow_contracts import ReviewedWorkflow, WorkflowRequest
from .storage import EVIDENCE_DIRECTORIES

ASSETS = Path(__file__).with_name("dashboard_assets")
SECRETS = ("llm_api_key",)
ROLES = ("ui_explorer", "api_explorer", "auth_db_explorer", "diagnosis")


def current_platform_revision():
    package = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for path in sorted(package.glob("*.py")):
        digest.update(path.name.encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def protect(data: bytes, decrypt=False) -> bytes:
    """Windows DPAPI: encrypted configuration is bound to the current OS user."""
    if os.name != "nt":
        raise ValueError("Secure saved credentials require Windows DPAPI on this installation")

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    result = Blob()
    crypt = ctypes.windll.crypt32
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ValueError("Unable to unlock project credentials for this Windows account")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(result.data)


class Project(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    kind: Literal["browser"] = "browser"
    mode: Literal["llm", "adaptive", "random", "fixed"] = "llm"
    fixed: list[FixedAction] = Field(default_factory=list, max_length=60)
    seed: int = 7
    browser_request: WorkflowRequest | None = None
    browser_plan: ReviewedWorkflow | None = None
    browser_credentials: dict[str, SessionReferences] = Field(default_factory=dict)
    browser_verification: VerificationProfile | None = None
    name: str = Field(default="Website", min_length=1, max_length=100)
    app_url: str
    max_actions: int = Field(default=60, ge=1, le=500)
    max_seconds: int = Field(default=600, ge=10, le=7200)
    max_model_tokens: int = Field(default=60000, ge=1000, le=1000000)
    browser_headless: bool = True
    llm_provider: str = "groq"
    llm_model: str = "qwen/qwen3.8-27b"
    llm_base_url: str = ""
    llm_reasoning_effort: str = "none"
    secret_updates: dict[str, str] = Field(default_factory=dict, exclude=True)

    @field_validator("app_url", "llm_base_url")
    @classmethod
    def valid_url(cls, value):
        if not value:
            return value
        try:
            url = httpx.URL(value)
            if url.scheme not in ("http", "https") or not url.host or url.username or url.password:
                raise ValueError()
        except Exception:
            raise ValueError("Use an HTTP(S) URL without embedded credentials") from None
        return value.rstrip("/")


    @model_validator(mode="after")
    def match_browser_request(self):
        if self.browser_request is None or str(httpx.URL(self.app_url)).rstrip("/") != str(self.browser_request.target.url).rstrip("/"):
            raise ValueError("Set the reviewed browser request to the project target URL")
        if self.browser_plan is not None and self.browser_plan.request != self.browser_request:
            raise PydanticCustomError("browser_plan_mismatch", "The reviewed plan differs from the project inputs.")
        if self.browser_plan is not None:
            try:
                compile_reviewed_plan(self.browser_plan, self.browser_verification)
            except ValueError:
                raise PydanticCustomError("invalid_requirement_coverage",
                                          "The requirement coverage references invalid checks or dependencies.") from None
            selection(self.browser_plan, self.mode, self.fixed, self.seed)
        return self


class StartProject(BaseModel):
    approved: bool = False
    review_token: str = ""


def read_json(path, fallback=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fallback


def effective_dashboard_settings():
    return ModelBrowserSettings()


def _settings_payload(cfg):
    return {key: (value.get_secret_value() if hasattr(value, "get_secret_value") else
                  str(value) if isinstance(value, Path) else value) for key, value in cfg.__dict__.items()}


class Dashboard:
    def __init__(self, cfg, root=None):
        self.cfg = cfg
        self.platform_revision = current_platform_revision()
        self.root = Path(root or ".local/dashboard").resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.process = None
        self.current_id = None
        self.session = secrets.token_urlsafe(32)
        self.projects_file = self.root / "projects.bin"
        self.projects = {}
        if self.projects_file.exists():
            self.projects = json.loads(protect(self.projects_file.read_bytes(), decrypt=True))
            self.projects = {key: {"config": {k:v for k,v in entry["config"].items() if k in Project.model_fields},
                                   "secrets": {k:v for k,v in entry["secrets"].items() if k in SECRETS}}
                             for key,entry in self.projects.items() if entry["config"].get("kind") == "browser"}
        for path in sorted(self.root.glob("run_*/worker.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            worker = read_json(path, {})
            if worker.get("status") == "RUNNING" and time.time() - worker.get("heartbeat", 0) < 10:
                self.current_id = path.parent.name
                break

    def defaults(self):
        return {"kind": "browser", "mode": "llm", "seed": 7, "name": "", "app_url": "",
                **{k: getattr(self.cfg, k) for k in ("llm_provider", "llm_model", "llm_base_url",
                    "llm_reasoning_effort", "max_actions", "max_seconds", "max_model_tokens", "browser_headless")}}

    def public_project(self, project_id):
        stored = self.projects[project_id]
        result = dict(stored["config"])
        result["id"] = project_id
        result["secrets_configured"] = {key: bool(stored["secrets"].get(key) or
            self.has_secret(key)) for key in SECRETS}
        if result["llm_provider"] == "groq" and self.cfg.groq_api_key.get_secret_value():
            result["secrets_configured"]["llm_api_key"] = True
        if result.get("kind") == "browser":
            result["review_token"] = self.review_token(project_id)
        return result

    def review_token(self, project_id):
        config = json.dumps(self.projects[project_id]["config"], sort_keys=True)
        return hashlib.sha256(config.encode()).hexdigest()

    def has_secret(self, key):
        value = getattr(self.cfg, key, None)
        return bool(value and value.get_secret_value())

    def save(self, project, project_id=None):
        project_id = project_id or "project_" + uuid4().hex[:12]
        previous = dict(self.projects.get(project_id, {}).get("secrets", {}))
        if set(project.secret_updates) - set(SECRETS):
            raise ValueError("Unknown credential field")
        for key, value in project.secret_updates.items():
            if value:
                previous[key] = value
        updated = {**self.projects, project_id: {"config": project.model_dump(mode="json"), "secrets": previous}}
        temp = self.root / "projects.tmp"
        temp.write_bytes(protect(json.dumps(updated).encode()))
        temp.replace(self.projects_file)
        self.projects = updated
        return self.public_project(project_id)

    def browser_settings_for(self, project_id):
        stored = self.projects[project_id]
        project = Project(**stored["config"])
        fields = {key: value for key, value in project.model_dump().items() if key in ModelBrowserSettings.model_fields}
        key = stored["secrets"].get("llm_api_key")
        if key:
            fields["llm_api_key"] = key
        cfg = ModelBrowserSettings(**{**_settings_payload(self.cfg), **fields})
        if project.mode == "llm" and not model_api_key(cfg):
            raise ValueError("Add a model API key in Model & credentials")
        return project, cfg

    def reviewed_launch(self, project, approved):
        if not approved:
            raise ValueError("Review and approve this browser plan before starting")
        if project.browser_plan is None:
            raise ValueError("Draft or import a browser plan in Project settings")
        launch = BrowserLaunch(name=project.name, plan=project.browser_plan, approved=True,
                               credentials=project.browser_credentials, verification=project.browser_verification)
        launch.check_local_references()
        return launch

    def running(self):
        if self.process is not None:
            return self.process.poll() is None
        if self.current_id:
            worker = read_json(self.root / self.current_id / "worker.json", {})
            return worker.get("status") == "RUNNING" and time.time() - worker.get("heartbeat", 0) < 10
        return False

    def start(self, project_id, approved=False, review_token=""):
        with self.lock:
            if self.running():
                raise ValueError("A run is already active. Stop it before starting another")
            if not approved or not secrets.compare_digest(self.review_token(project_id), review_token):
                raise ValueError("Review and approve the current saved browser project before starting")
            project, cfg = self.browser_settings_for(project_id)
            launch = self.reviewed_launch(project, approved)
            return self.launch_worker(cfg, {"kind": "browser", "launch": launch.model_dump(mode="json"),
                "mode": project.mode, "seed": project.seed, "fixed": [a.model_dump() for a in project.fixed]},
                {"project_id": project_id, "project_name": project.name,
                 "app_url": str(launch.plan.request.target.url), "workflow": "reviewed_browser"})

    def start_browser(self, launch):
        with self.lock:
            if self.running():
                raise ValueError("A run is already active. Stop it before starting another")
            if not model_api_key(self.cfg):
                raise ValueError("Configure a local model credential before starting a browser run")
            launch.check_local_references()
            cfg = ModelBrowserSettings(**_settings_payload(self.cfg))
            return self.launch_worker(cfg, {"kind": "browser", "launch": launch.model_dump(mode="json")},
                {"project_name": launch.name, "app_url": str(launch.plan.request.target.url),
                 "workflow": "reviewed_browser"})

    def launch_worker(self, cfg, command, metadata):
        run_id = "run_" + uuid4().hex[:12]
        control = self.root / run_id
        control.mkdir()
        settings = _settings_payload(cfg)
        settings.update(dashboard_run_id=run_id, stop_file=str(control / "stop"), live_stream_dir=str(control))
        metadata.update(started_at=time.time(), run_id=run_id, platform_revision=self.platform_revision,
                        limits={"actions": cfg.max_actions, "seconds": cfg.max_seconds,
                                "model_tokens": cfg.max_model_tokens})
        (control / "control.json").write_text(json.dumps(metadata), encoding="utf-8")
        self.process = subprocess.Popen([sys.executable, "-m", "qa_poc.dashboard_worker"], stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        self.process.stdin.write(json.dumps({**command, "settings": settings}) + "\n")
        self.process.stdin.close()
        self.current_id = run_id
        return {"run_id": run_id}

    def stop(self):
        with self.lock:
            if self.running():
                (self.root / self.current_id / "stop").touch()
            return {"status": "STOPPING" if self.running() else "IDLE"}

    def folder(self, run_id):
        if not re.fullmatch(r"run_[a-f0-9]{12}", run_id):
            raise HTTPException(404, "Run not found")
        return self.cfg.runs_dir.resolve() / run_id

    def snapshot(self, run_id):
        folder = self.folder(run_id)
        control = self.root / run_id
        metadata = read_json(control / "control.json", {})
        board = read_json(folder / "shared_state.json", {})
        report = read_json(folder / "report.json")
        active = run_id == self.current_id and self.running()
        status = ("STOPPING" if (control / "stop").exists() else "RUNNING") if active else ("COMPLETED" if report else "INTERRUPTED")
        worker = read_json(control / "worker.json", {})
        worker_error = ""
        if not active and not report and worker.get("status") == "FAILED":
            status = "BLOCKED"
            worker_error = f"Worker failed before writing a report ({worker.get('error_type', 'unknown error')})"
        if active and not board:
            status = "STARTING" if not (control / "stop").exists() else "STOPPING"
        events = []
        for name in ("tool_events.jsonl", "provider_events.jsonl", "browser_events.jsonl", "errors.jsonl"):
            try:
                for line in (folder / name).read_text(encoding="utf-8").splitlines()[-100:]:
                    try:
                        entry = json.loads(line)
                        entry["kind"] = name.removesuffix(".jsonl")
                        events.append(entry)
                    except ValueError:
                        pass
            except OSError:
                pass
        events.sort(key=lambda item: item.get("timestamp", ""))
        assertions = report["assertions"] if report else list(board.get("assertions", {}).values())
        return {"run_id": run_id, "status": status, "metadata": metadata,
                "mode": report.get("execution_mode") if report else board.get("mode"),
                "started_at": board.get("started_at"), "agent_status": board.get("agent_status", {}),
                "assertions": assertions, "budgets": board.get("budgets", {}), "events": events[-100:],
                "stop_reason": report.get("stop_reason", "") if report else board.get("stop_reason") or worker_error,
                "report_available": report is not None, "frame": read_json(control / "frame.json")}


def create_app(cfg=None, root=None):
    state = Dashboard(cfg or effective_dashboard_settings(), root)

    @asynccontextmanager
    async def lifespan(app):
        yield
        state.stop()
        if state.running() and state.process is not None:
            # A bounded model request may still be returning; allow cleanup to finish.
            await asyncio.to_thread(state.process.wait, timeout=90)

    app = FastAPI(title="QA control", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.dashboard = state

    @app.middleware("http")
    async def guard(request, call_next):
        host = request.url.hostname
        if host not in ("127.0.0.1", "localhost", "testserver"):
            return JSONResponse({"detail": "Dashboard is available on localhost only"}, status_code=403)
        origin = request.headers.get("origin")
        if origin and origin != str(request.base_url).rstrip("/"):
            return JSONResponse({"detail": "Cross-origin requests are disabled"}, status_code=403)
        if request.url.path.startswith("/api/"):
            if not secrets.compare_digest(request.cookies.get("qa_dashboard", ""), state.session):
                return JSONResponse({"detail": "Open the dashboard to start a local session"}, status_code=401)
            if request.method in ("POST", "PUT", "DELETE") and "application/json" not in request.headers.get("content-type", ""):
                return JSONResponse({"detail": "JSON request required"}, status_code=415)
        if (request.method == "POST" and request.url.path.startswith("/api/")
                and request.url.path.endswith(("/start", "/draft"))
                and current_platform_revision() != state.platform_revision):
            return JSONResponse({"detail": "QA Studio code changed. Restart the dashboard before drafting or starting a run."},
                                status_code=409)
        response = await call_next(request)
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
        return response

    @app.exception_handler(ValidationError)
    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        types = {error["type"] for error in exc.errors()}
        if "browser_plan_mismatch" in types:
            return JSONResponse({"detail": "The plan differs from the project inputs. Select Draft plan, import matching inputs, or clear the old plan before saving."},
                                status_code=422)
        if "invalid_requirement_coverage" in types:
            return JSONResponse({"detail": "Check the requirement mappings and dependencies in the reviewed plan."},
                                status_code=422)
        return JSONResponse({"detail": "Configuration contains invalid values"}, status_code=422)

    @app.get("/")
    @app.get("/browser-workspace")
    def index():
        response = FileResponse(ASSETS / "index.html")
        response.set_cookie("qa_dashboard", state.session, httponly=True, samesite="strict")
        return response

    @app.get("/api/projects")
    def projects():
        return {"projects": [state.public_project(key) for key in state.projects], "defaults": state.defaults(),
                "inherited_secrets": {key: state.has_secret(key) for key in SECRETS}}

    @app.post("/api/projects")
    def save_project(project: Project):
        try:
            with state.lock:
                return state.save(project)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.put("/api/projects/{project_id}")
    def update_project(project_id: str, project: Project):
        if project_id not in state.projects:
            raise HTTPException(404, "Project not found")
        try:
            with state.lock:
                return state.save(project, project_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/projects/{project_id}/validate")
    def validate(project_id: str):
        if project_id not in state.projects:
            raise HTTPException(404, "Project not found")
        try:
            project, _ = state.browser_settings_for(project_id)
            warnings = []
            if project.browser_plan:
                launch = state.reviewed_launch(project, approved=True)
                profile = launch.verification
                if launch.plan.requirements is None:
                    warnings.append("The reviewed plan has no requirement mapping.")
                if profile is not None:
                    checks = compile_reviewed_plan(launch.plan, profile)
                    missing = [rule for rule, login in authentication_prerequisites(launch.plan, checks, profile).items()
                               if not login]
                    if missing:
                        warnings.append("Authenticated API checks need a dependency on sign-in in the same session: "
                                        + ", ".join(missing))
            else:
                resolve_session_accounts(project.browser_credentials)
                warnings.append("Draft or import a plan before approval.")
            return {"status": "READY", "message": "Project configuration and available credential references checked",
                    "warnings": warnings}
        except Exception as exc:
            message = str(exc) if isinstance(exc, ValueError) else "Connection verification failed. Check the target services and credentials."
            raise HTTPException(400, message) from None

    @app.post("/api/projects/{project_id}/start")
    def start(project_id: str, options: StartProject | None = None):
        if project_id not in state.projects:
            raise HTTPException(404, "Project not found")
        try:
            return state.start(project_id, approved=bool(options and options.approved),
                               review_token=options.review_token if options else "")
        except Exception as exc:
            message = str(exc) if isinstance(exc, ValueError) else "Run could not start. Verify the project connections."
            raise HTTPException(409 if state.running() else 400, message) from None

    @app.post("/api/projects/{project_id}/draft")
    def draft_project(project_id: str):
        from .browser_workflow import draft_workflow
        if project_id not in state.projects:
            raise HTTPException(404, "Project not found")
        try:
            project, cfg = state.browser_settings_for(project_id)
            if project.kind != "browser" or project.browser_request is None:
                raise ValueError("Save a generic website project before drafting")
            drafts = state.root / "drafts" / project_id
            drafts.mkdir(parents=True, exist_ok=True)
            return draft_workflow(cfg, project.browser_request, trace_path=drafts / f"{uuid4().hex}.trace.json")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except Exception:
            raise HTTPException(400, "Draft unavailable. Check the model credential and provider limits.") from None

    @app.post("/api/browser/draft")
    def draft_browser(request: WorkflowRequest):
        from .browser_workflow import draft_workflow
        try:
            return draft_workflow(state.cfg, request)
        except Exception:
            raise HTTPException(400, "Draft unavailable. Check the model credential and provider limits.") from None

    @app.post("/api/browser/start")
    def start_browser(launch: BrowserLaunch):
        try:
            return state.start_browser(launch)
        except ValueError as exc:
            raise HTTPException(409 if state.running() else 400, str(exc)) from None
        except Exception:
            raise HTTPException(400, "The browser run could not start.") from None

    @app.post("/api/stop")
    def stop():
        return state.stop()

    @app.get("/api/runs")
    def runs():
        ids = {p.name for p in state.cfg.runs_dir.glob("run_*") if re.fullmatch(r"run_[a-f0-9]{12}", p.name)}
        ids.update(path.parent.name for path in state.root.glob("run_*/worker.json")
                   if re.fullmatch(r"run_[a-f0-9]{12}", path.parent.name)
                   and read_json(path, {}).get("status") == "FAILED")
        if state.current_id:
            ids.add(state.current_id)
        result = []
        for run_id in ids:
            folder = state.folder(run_id)
            report = read_json(folder / "report.json", {})
            control = read_json(state.root / run_id / "control.json", {})
            board = read_json(folder / "shared_state.json", {})
            result.append({"run_id": run_id, "project_name": control.get("project_name", "QA run"),
                "mode": report.get("execution_mode", board.get("mode", "browser_llm")),
                "report_available": bool(report), "started_at": board.get("started_at", ""),
                "active": run_id == state.current_id and state.running(),
                "counts": {outcome: sum(c["outcome"] == outcome for c in report.get("assertions", []))
                    for outcome in ("PASS", "FAIL", "BLOCKED", "INCONCLUSIVE")}})
        return {"runs": sorted(result, key=lambda item: item["started_at"], reverse=True),
                "current_run_id": state.current_id if state.running() else None}

    @app.get("/api/runs/{run_id}")
    def snapshot(run_id: str):
        return state.snapshot(run_id)

    @app.get("/api/runs/{run_id}/events")
    async def events(run_id: str, request: Request):
        state.folder(run_id)
        async def generate():
            while not await request.is_disconnected():
                snapshot = await asyncio.to_thread(state.snapshot, run_id)
                yield "event: snapshot\ndata: " + json.dumps(snapshot) + "\n\n"
                if snapshot["status"] not in ("STARTING", "RUNNING", "STOPPING"):
                    return
                await asyncio.sleep(1)
        return StreamingResponse(generate(), media_type="text/event-stream")

    @app.get("/api/runs/{run_id}/frame")
    def frame(run_id: str):
        state.folder(run_id)
        path = state.root / run_id / "frame.jpg"
        try:
            image = path.read_bytes()
        except OSError as exc:
            raise HTTPException(404, "Waiting for browser") from exc
        return Response(image, media_type="image/jpeg")

    @app.get("/api/runs/{run_id}/report")
    def report(run_id: str):
        folder = state.folder(run_id)
        data = read_json(folder / "report.json")
        if not data:
            raise HTTPException(404, "Report is available when the run finishes")
        refs = [str(path.relative_to(folder)).replace("\\", "/") for sub in EVIDENCE_DIRECTORIES
                for path in (folder / sub).glob("*") if path.is_file()]
        control = state.root / run_id
        delivery = read_json(control / "report_delivery.json", None)
        return {"report": data, "evidence": refs, "delivery": delivery}

    @app.get("/api/runs/{run_id}/report.pdf")
    def report_pdf(run_id: str, include_source: bool = False):
        from .report_pdf import ensure_pdf

        folder = state.folder(run_id)
        data = read_json(folder / "report.json")
        if not data:
            raise HTTPException(404, "Report is available when the run finishes")
        metadata = read_json(state.root / run_id / "control.json", {})
        try:
            path = ensure_pdf(folder, state.cfg.browsers_path, data, metadata.get("project_name") or "QA Studio",
                              include_source=include_source)
            pdf = path.read_bytes()
        except (OSError, ValueError, subprocess.SubprocessError):
            raise HTTPException(503, "Could not generate the PDF. Check your local Chromium installation and try again.") from None
        suffix = "-with-source" if include_source else ""
        return Response(pdf, media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="qa-report-{run_id}{suffix}.pdf"'})

    @app.get("/api/runs/{run_id}/artifacts/{artifact:path}")
    def artifact(run_id: str, artifact: str):
        folder = state.folder(run_id).resolve()
        path = (folder / artifact).resolve()
        if not path.is_relative_to(folder) or not path.is_file() or path.suffix not in (".json", ".jsonl", ".png"):
            raise HTTPException(404, "Evidence not found")
        # No HTML/SVG execution or arbitrary source/credential file access.
        return FileResponse(path)

    app.mount("/assets", StaticFiles(directory=ASSETS), name="assets")
    return app
