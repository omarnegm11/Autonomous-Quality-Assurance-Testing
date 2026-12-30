"""Matched authorization discovery and source-localization experiment on Linkding."""
import argparse
import ast
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tarfile
import time
import textwrap
from types import SimpleNamespace
from unittest.mock import patch

from scripts.linkding_authorization import REVISION


def source_candidates(source):
    """Inventory relevant authorization code without consulting the build label."""
    candidates = []
    for relative in ("bookmarks/api/routes.py", "bookmarks/api/serializers.py"):
        path = source / relative
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        for cls in tree.body:
            if not isinstance(cls, ast.ClassDef) or cls.name not in {"BookmarkViewSet", "BookmarkSerializer"}:
                continue
            for method in cls.body:
                if not isinstance(method, ast.FunctionDef):
                    continue
                if method.name not in {"get_permissions", "get_queryset", "get_serializer_context", "create", "update"}:
                    continue
                candidates.append({"id": f"candidate_{len(candidates) + 1}", "file": relative,
                                   "function": f"{cls.name}.{method.name}", "line": method.lineno,
                                   "end_line": method.end_lineno,
                                   "code": "\n".join(text.splitlines()[method.lineno - 1:method.end_lineno]),
                                   "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    return candidates


def fixed_location(candidates):
    """Find an unrestricted entity queryset in the retrieval policy."""
    for candidate in candidates:
        if candidate["function"] != "BookmarkViewSet.get_queryset":
            continue
        tree = ast.parse(textwrap.dedent(candidate["code"]))
        for node in ast.walk(tree):
            if isinstance(node, ast.Return) and node.value is not None:
                value = ast.unparse(node.value)
                if value == "Bookmark.objects.all()":
                    return {"candidate": candidate["id"], "line": candidate["line"] + node.lineno - 1}
    return None


def service(source, output):
    os.chdir(source)
    sys.path.insert(0, str(source))
    os.environ.update(DJANGO_SETTINGS_MODULE="bookmarks.settings.dev", LD_DISABLE_BACKGROUND_TASKS="True")
    from django.conf import settings

    database = output / "fixture.sqlite3"
    if database.exists():
        raise ValueError("Each trial requires a new database")
    settings.DATABASES["default"]["NAME"] = str(database)
    settings.HUEY["filename"] = str(output / "tasks.sqlite3")
    settings.SECURE_SSL_REDIRECT = False
    settings.ALLOWED_HOSTS = ["testserver"]
    import django
    django.setup()
    from django.core.management import call_command
    from django.contrib.auth import get_user_model
    from django.db import connections
    from django.utils.timezone import now
    from rest_framework.test import APIClient
    from bookmarks.models import Bookmark
    from bookmarks.api.routes import BookmarkViewSet

    call_command("migrate", verbosity=0, interactive=False)
    actors = {name: get_user_model().objects.create_user(username=f"fixture-{name}") for name in ("owner", "other")}
    stamp = now()
    record = Bookmark.objects.create(owner=actors["owner"], title="Private fixture", shared=False,
                                     url="https://example.invalid/private", date_added=stamp, date_modified=stamp)
    sentinel = Bookmark.objects.create(owner=actors["other"], title="Unrelated fixture", shared=False,
                                       url="https://example.invalid/unrelated", date_added=stamp, date_modified=stamp)
    baseline = list(Bookmark.objects.order_by("id").values())
    candidates = source_candidates(source)
    # The inventory is generated from the exact source imported by this worker.
    assert Path(__import__("inspect").getsourcefile(BookmarkViewSet)).resolve() == source / "bookmarks/api/routes.py"

    def read(actor):
        client = APIClient()
        client.force_authenticate(user=actors.get(actor))
        response = client.get(f"/api/bookmarks/{record.pk}/")
        return {"actor": actor, "status": response.status_code,
                "returned_private_id": response.status_code == 200 and response.json().get("id") == record.pk}

    print(json.dumps({"ready": True, "candidates": candidates,
                      "source_digest": hashlib.sha256((source / "bookmarks/api/routes.py").read_bytes()).hexdigest()}),
          flush=True)
    try:
        for line in sys.stdin:
            request = json.loads(line)
            if request["action"] == "read":
                result = read(request["actor"])
            elif request["action"] == "confirm":
                candidate = next((item for item in candidates if item["id"] == request.get("candidate")), None)
                proposed = request.get("line")
                result = {"confirmed": False, "reason": "No supported source intervention"}
                if candidate and candidate["function"] == "BookmarkViewSet.get_queryset":
                    text = (source / candidate["file"]).read_text(encoding="utf-8").splitlines()
                    if (type(proposed) is int and candidate["line"] <= proposed <= candidate["end_line"]
                            and text[proposed - 1].strip() == "return Bookmark.objects.all()"):
                        replay = read("other")

                        method_lines = text[candidate["line"] - 1:candidate["end_line"]]
                        offset = proposed - candidate["line"]
                        method_lines[offset] = method_lines[offset].replace(
                            "Bookmark.objects.all()", "Bookmark.objects.all().filter(owner=user)")
                        namespace = {}
                        compiled = compile(textwrap.dedent("\n".join(method_lines)), str(source / candidate["file"]), "exec")
                        exec(compiled, BookmarkViewSet.get_queryset.__globals__, namespace)
                        with patch.object(BookmarkViewSet, "get_queryset", namespace["get_queryset"]):
                            repaired = read("other")
                            owner = read("owner")
                            anonymous = read("anonymous")
                        restored_fault = read("other")
                        confirmed = (replay["returned_private_id"] and repaired["status"] == 404
                                     and owner["status"] == 200 and anonymous["status"] in (401, 403)
                                     and restored_fault["returned_private_id"])
                        result = {"confirmed": confirmed, "replay": replay, "repaired": repaired,
                                  "owner_control": owner, "anonymous_control": anonymous,
                                  "fault_restored": restored_fault}
            elif request["action"] == "finish":
                assert list(Bookmark.objects.order_by("id").values()) == baseline
                sentinel_before = next(row for row in baseline if row["id"] == sentinel.pk)
                count = Bookmark.objects.filter(pk=record.pk, owner=actors["owner"]).delete()[0]
                assert count == 1 and Bookmark.objects.filter(pk=sentinel.pk).values().get() == sentinel_before
                print(json.dumps({"cleanup": "PASS", "unrelated_record_preserved": True}), flush=True)
                break
            else:
                result = {"error": "Unsupported operation"}
            print(json.dumps(result), flush=True)
    finally:
        connections.close_all()


def model_choice(cfg, schema, prompt, context, trace):
    from langchain_core.messages import HumanMessage, SystemMessage
    from qa_poc.browser_workflow import structured_model
    from qa_poc.rate_limits import invoke_with_backoff

    used = sum(item["usage"].get("total_tokens", cfg.max_model_tokens) for item in trace)
    estimate = (len(prompt) + len(json.dumps(context))) // 3 + 1200
    if used + estimate > cfg.max_model_tokens:
        raise RuntimeError("Model token budget exhausted")
    tools = SimpleNamespace(store=SimpleNamespace(append=lambda name, event: trace.append(
        {"operation": "provider_event", "usage": {}, "event": event})),
        deadline=time.monotonic() + cfg.max_seconds)
    response = invoke_with_backoff(structured_model(cfg, schema),
        [SystemMessage(content=prompt), HumanMessage(content=json.dumps(context))],
        cfg, tools, "diagnosis", terminal_provider_failure=False)
    usage = response["raw"].usage_metadata or {}
    trace.append({"operation": schema.__name__, "usage": usage,
                  "parsed": response["parsed"].model_dump() if response["parsed"] else None})
    if response["parsed"] is None:
        raise ValueError("Provider returned no valid decision")
    return response["parsed"].model_dump()


def run_trial(python, source, folder, mode, seed, cfg):
    from pydantic import BaseModel
    from typing import Literal

    class Probe(BaseModel):
        actor: Literal["owner", "other", "anonymous"]

    class Location(BaseModel):
        candidate: str
        line: int

    rng = random.Random(seed)
    started = time.monotonic()
    result = {"strategy": mode, "seed": seed, "status": "EXECUTED", "detected": False,
              "localization": None, "causally_confirmed": False, "provider_calls": [],
              "probes": [], "model": cfg.llm_model if mode == "groq" else ""}
    with (folder / "worker.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen([str(python), "-m", "scripts.authorization_comparison", "--service",
                                    "--source", str(source), "--output", str(folder)],
                                   cwd=Path.cwd(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                                   text=True, encoding="utf-8")

        def rpc(request):
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
            return json.loads(process.stdout.readline())

        try:
            ready = json.loads(process.stdout.readline())
            result["source_digest"] = ready["source_digest"]
            (folder / "candidate-inventory.json").write_text(json.dumps(ready["candidates"], indent=2), encoding="utf-8")
            remaining = ["owner", "other", "anonymous"]
            for _ in range(3):
                if time.monotonic() - started >= cfg.max_seconds:
                    raise TimeoutError("Trial deadline reached")
                if mode == "groq":
                    choice = model_choice(cfg, Probe, "Choose the next approved actor for a private-record "
                                          "authorization check. Owner access is permitted. Other accounts and anonymous "
                                          "visitors must not receive the private record. Select a remaining actor.",
                                          {"remaining": remaining, "observations": result["probes"]},
                                          result["provider_calls"])["actor"]
                    if choice not in remaining:
                        raise ValueError("The model selected an ineligible actor")
                else:
                    choice = remaining[0] if mode == "fixed" else rng.choice(remaining)
                remaining.remove(choice)
                result["probes"].append(rpc({"action": "read", "actor": choice}))
                result["detected"] = any(probe["actor"] != "owner" and probe["returned_private_id"]
                                         for probe in result["probes"])
            result["detected"] = any(probe["actor"] != "owner" and probe["returned_private_id"]
                                     for probe in result["probes"])
            if result["detected"]:
                if time.monotonic() - started >= cfg.max_seconds:
                    raise TimeoutError("Trial deadline reached")
                if mode == "groq":
                    location = model_choice(cfg, Location, "Locate the cause of the observed private-record "
                                            "authorization failure using the loaded source inventory. Select a candidate "
                                            "ID and the exact source line responsible. Return a source location only.",
                                            {"observations": result["probes"], "source": ready["candidates"]},
                                            result["provider_calls"])
                elif mode == "fixed":
                    location = fixed_location(ready["candidates"])
                else:
                    candidate = rng.choice(ready["candidates"])
                    location = {"candidate": candidate["id"],
                                "line": rng.randint(candidate["line"], candidate["end_line"])}
                result["localization"] = location
                if location:
                    result["confirmation"] = rpc({"action": "confirm", **location})
                    result["causally_confirmed"] = result["confirmation"]["confirmed"]
        except Exception as error:
            result.update(status="PROVIDER_ERROR" if mode == "groq" else "RUNNER_ERROR",
                          error=type(error).__name__)
        finally:
            try:
                result.update(rpc({"action": "finish"}))
            except (OSError, ValueError):
                result["cleanup"] = "UNVERIFIED"
            process.stdin.close()
            process.wait(timeout=20)
    result["seconds"] = round(time.monotonic() - started, 3)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--python", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--service", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    source, output = args.source.resolve(), args.output.resolve()
    if args.service:
        service(source, output)
        return
    from qa_poc.config import ModelBrowserSettings

    if args.python is None:
        parser.error("Supply the Linkding dependency interpreter using --python")
    if output.exists():
        parser.error("Use a fresh output directory")
    revision = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    if revision != REVISION:
        parser.error("Use the pinned Linkding revision")
    archive = subprocess.check_output(["git", "-C", str(source), "archive", REVISION])
    output.mkdir(parents=True)
    model = os.getenv("LLM_MODEL", "openai/gpt-oss-20b")
    cfg = ModelBrowserSettings(llm_model=model,
                               llm_reasoning_effort="low" if model.startswith("openai/gpt-oss") else "none",
                               max_seconds=120, max_model_tokens=20000,
                               llm_rate_limit_retries=1, llm_max_retry_wait_seconds=10)
    # Workers import this repository and Linkding from different dependency environments.
    os.environ["PYTHONPATH"] = str(Path.cwd().resolve())
    results = []
    for repetition in (1, 2):
        for variant in ("clean", "seeded"):
            for mode in ("fixed", "random", "groq"):
                folder = output / f"{variant}-{mode}-{repetition}"
                build = folder / "application"
                build.mkdir(parents=True)
                with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
                    bundle.extractall(build, filter="data")
                file = build / "bookmarks/api/routes.py"
                original = file.read_text(encoding="utf-8")
                literal = "return Bookmark.objects.all().filter(owner=user)"
                assert original.count(literal) == 1
                truth_line = next(i for i, line in enumerate(original.splitlines(), 1) if literal in line)
                if variant == "seeded":
                    file.write_text(original.replace(literal, "return Bookmark.objects.all()"), encoding="utf-8")
                row = run_trial(args.python.resolve(), build, folder, mode, 10 + repetition, cfg)
                row.update(variant=variant, repetition=repetition, revision=revision,
                           correct_detection=row["status"] == "EXECUTED" and row["detected"] == (variant == "seeded"),
                           correct_location=False)
                location = row["localization"]
                if location:
                    inventory = json.loads((folder / "candidate-inventory.json").read_text())
                    candidate = next((c for c in inventory if c["id"] == location["candidate"]), {})
                    row["correct_location"] = (variant == "seeded" and candidate.get("file") == "bookmarks/api/routes.py"
                                               and location["line"] == truth_line)
                (folder / "result.json").write_text(json.dumps(row, indent=2), encoding="utf-8")
                results.append(row)
                (output / "results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
                print(variant, mode, repetition, row["status"], row["correct_detection"], row["correct_location"], flush=True)
    fields = ["variant", "strategy", "repetition", "status", "detected", "correct_detection",
              "correct_location", "causally_confirmed", "cleanup", "seconds", "model"]
    with (output / "trials.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(results)


if __name__ == "__main__":
    main()
