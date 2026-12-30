"""Evaluate Linkding object authorization using isolated synthetic databases."""
import argparse
from contextlib import nullcontext
import hashlib
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

REVISION = "24b5ad6cc9bde497b5d1b1e86aed5a2fb7d25c2f"


def worker(source, database, variant):
    if database.exists():
        raise ValueError("Use a fresh database for every authorization attempt")
    sys.path.insert(0, str(source))
    os.environ["DJANGO_SETTINGS_MODULE"] = "bookmarks.settings.dev"
    os.environ["LD_DISABLE_BACKGROUND_TASKS"] = "True"
    from django.conf import settings

    settings.DATABASES["default"]["NAME"] = str(database)
    settings.HUEY["filename"] = str(database.parent / "tasks.sqlite3")
    settings.SECURE_SSL_REDIRECT = False
    settings.ALLOWED_HOSTS = ["testserver"]
    import django

    django.setup()
    from django.contrib.auth import get_user_model
    from django.contrib.sessions.models import Session
    from django.core.management import call_command
    from django.db import connections
    from django.utils.timezone import now
    from django.test import Client
    from rest_framework.test import APIClient
    from bookmarks.api.routes import BookmarkViewSet
    from bookmarks.models import Bookmark

    call_command("migrate", verbosity=0, interactive=False)
    users = get_user_model()
    owner = users.objects.create_user(username="authorization-owner")
    other = users.objects.create_user(username="authorization-other")
    stamp = now()
    record = Bookmark.objects.create(owner=owner, title="Private authorization fixture",
                                     url="https://example.invalid/private-fixture", shared=False,
                                     date_added=stamp, date_modified=stamp)
    sentinel = Bookmark.objects.create(owner=other, title="Unrelated fixture",
                                       url="https://example.invalid/unrelated-fixture", shared=False,
                                       date_added=stamp, date_modified=stamp)
    before = list(Bookmark.objects.order_by("id").values("id", "title", "owner_id", "shared"))
    original = BookmarkViewSet.get_queryset
    lines, first_line = inspect.getsourcelines(original)
    location = first_line + next(i for i, line in enumerate(lines) if "filter(owner=user)" in line)
    source_file = Path(inspect.getsourcefile(original))

    def remove_owner_filter(view):
        if view.action == "retrieve":
            return Bookmark.objects.all()
        return original(view)

    endpoint = f"/api/bookmarks/{record.pk}/"
    client = APIClient()
    responses = []
    mutation = patch.object(BookmarkViewSet, "get_queryset", remove_owner_filter) if variant == "seeded" else nullcontext()
    with mutation:
        for actor in (owner, other, None):
            client.force_authenticate(user=actor)
            response = client.get(endpoint)
            responses.append({"actor": "owner" if actor == owner else "other" if actor else "anonymous",
                              "status": response.status_code,
                              "returned_fixture": response.status_code == 200 and response.json().get("id") == record.pk})
        client.force_authenticate(user=other)
        replay = client.get(endpoint)
        replay_status = replay.status_code
    client.force_authenticate(user=other)
    restored_status = client.get(endpoint).status_code
    session_client = Client()
    session_client.force_login(owner)
    signed_in_status = session_client.get(endpoint).status_code
    expired_session = session_client.session.session_key
    Session.objects.filter(session_key=expired_session).delete()
    expired_status = session_client.get(endpoint).status_code
    after = list(Bookmark.objects.order_by("id").values("id", "title", "owner_id", "shared"))
    owner_read, other_read, anonymous_read = responses
    detected = other_read["returned_fixture"]
    expected = variant == "seeded"
    assert owner_read["status"] == 200
    assert anonymous_read["status"] in (401, 403)
    assert other_read["status"] == (200 if expected else 404)
    assert detected == expected and replay_status == other_read["status"]
    assert restored_status == 404 and before == after
    assert signed_in_status == 200 and expired_status in (401, 403)
    sentinel_before = before[1]
    removed = Bookmark.objects.filter(pk=record.pk, owner=owner).delete()[0]
    assert removed == 1 and not Bookmark.objects.filter(pk=record.pk).exists()
    assert Bookmark.objects.filter(pk=sentinel.pk).values("id", "title", "owner_id", "shared").get() == sentinel_before
    connections.close_all()
    return {"variant": variant, "outcome": "PASS", "responses": responses, "record_id": record.pk,
            "detected": detected, "replay_status": replay_status, "restored_status": restored_status,
            "session_before_expiry": signed_in_status, "session_after_expiry": expired_status,
            "database_unchanged_by_reads": before == after, "cleanup": "PASS",
            "unrelated_record_preserved": True,
            "injected_location": {"file": str(source_file.relative_to(source)), "line": location,
                                  "sha256": hashlib.sha256(source_file.read_bytes()).hexdigest()},
            "attribution": "Evaluator-known injected location", "automatic_localization": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--python", type=Path, help="Interpreter with the pinned application's dependencies")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--worker", choices=["clean", "seeded", "restored"], help=argparse.SUPPRESS)
    args = parser.parse_args()
    source = args.source.resolve()
    output = args.output.resolve()
    if args.worker:
        result = worker(source, output / "fixture.sqlite3", args.worker)
        (output / "result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        return
    if not args.python:
        parser.error("--python is required")
    revision = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    if revision != REVISION:
        parser.error("The source checkout must match the benchmark revision")
    dirty = subprocess.check_output(["git", "-C", str(source), "status", "--porcelain",
                                     "--untracked-files=no"], text=True)
    if dirty:
        parser.error("Use a checkout with unmodified tracked source")
    output.mkdir(parents=True, exist_ok=True)
    if (output / "summary.json").exists():
        parser.error("Use a new output directory to preserve previous attempts")
    results = []
    for repetition in (1, 2):
        for variant in ("clean", "seeded", "restored"):
            folder = output / f"{variant}-{repetition}"
            folder.mkdir(exist_ok=False)
            with (folder / "execution.log").open("w", encoding="utf-8") as log:
                try:
                    process = subprocess.run([str(args.python.resolve()), str(Path(__file__).resolve()),
                                              "--source", str(source), "--output", str(folder), "--worker", variant],
                                             cwd=source, stdout=log, stderr=log, timeout=120)
                    exit_code = process.returncode
                except subprocess.TimeoutExpired:
                    exit_code = 124
            result = {"variant": variant, "repetition": repetition, "revision": revision,
                      "outcome": "ERROR", "exit_code": exit_code}
            if exit_code == 0:
                result.update(json.loads((folder / "result.json").read_text(encoding="utf-8")))
            results.append(result)
            (output / "summary.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
            print(variant, repetition, result["outcome"], flush=True)
    if any(row["outcome"] != "PASS" for row in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
