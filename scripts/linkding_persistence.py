"""Check post-save persistence on an isolated copy of the pinned Linkding database."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, closing
import json
import os
from pathlib import Path
import secrets
from shutil import copyfile
import sqlite3
import subprocess
import sys
from threading import Thread
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from playwright.sync_api import expect, sync_playwright


REVISION = "24b5ad6cc9bde497b5d1b1e86aed5a2fb7d25c2f"
USERNAME = "qa-persistence"
TITLE = "Persistence fixture"
BOOKMARK_URL = "https://qa-fixture.invalid/bookmark"


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *_):
        pass


class FixtureServer(WSGIServer):
    request_queue_size = 64


@contextmanager
def serve(app):
    with make_server("127.0.0.1", 0, app, server_class=FixtureServer, handler_class=QuietHandler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def lookup(database, identifier):
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
        row = connection.execute("SELECT id, title, url FROM bookmarks_bookmark WHERE id = ?", (identifier,)).fetchone()
    return dict(zip(("id", "title", "url"), row)) if row else None


def read_layers(page, url, database, identifier):
    response = page.request.get(f"{url}/api/bookmarks/{identifier}/")
    assert response.status in (200, 404), f"Unexpected API status {response.status}"
    payload = response.json() if response.ok else None
    return {"api_status": response.status,
            "api": {key: payload[key] for key in ("id", "title", "url")} if payload else None,
            "sqlite": lookup(database, identifier)}


def trial(browser, app, folder, database, remove_bookmark, password, variant):
    with serve(app) as url, browser.new_context(java_script_enabled=False, service_workers="block", locale="en-US") as context:
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(url + "/") else route.abort())
        page = context.new_page()
        page.set_default_timeout(8000)
        page.goto(url + "/login/")
        page.locator('input[name="username"]').fill(USERNAME)
        page.locator('input[name="password"]').fill(password)
        page.locator('[type="submit"]').click()
        expect(page).to_have_url(url + "/bookmarks")
        csrf = next(cookie["value"] for cookie in context.cookies(url) if cookie["name"] == "ld_csrftoken")
        save = page.request.post(url + "/api/bookmarks/", data={"url": BOOKMARK_URL, "title": TITLE},
                                 headers={"X-CSRFToken": csrf})
        assert save.status == 201, f"Unexpected save status {save.status}"
        identifier = save.json()["id"]
        page.reload()
        receipt = page.locator(f'li[data-bookmark-id="{identifier}"]').filter(has=page.get_by_text(TITLE, exact=True))
        expect(receipt).to_be_visible()
        record = {"id": identifier, "title": TITLE, "url": BOOKMARK_URL}
        before = read_layers(page, url, database, identifier)
        assert before == {"api_status": 200, "api": record, "sqlite": record}
        page.screenshot(path=folder / "saved.png")

        # Fault injection affects only the created fixture row in this trial's disposable snapshot.
        removed = 0
        if variant == "lost":
            assert remove_bookmark(identifier) == 1

        page.reload()
        current = page.locator(f'li[data-bookmark-id="{identifier}"]')
        present = current.count() == 1
        page.screenshot(path=folder / "reloaded.png")
        if present:
            next_action = "open_retained_record"
            page.goto(f"{url}/bookmarks/{identifier}/edit")
            expect(page.locator('input[name="title"]')).to_have_value(TITLE)
        else:
            next_action = "reconcile_missing_record"
        after = read_layers(page, url, database, identifier)
        expected = {"api_status": 200, "api": record, "sqlite": record} if variant == "clean" else {
            "api_status": 404, "api": None, "sqlite": None,
        }
        assert present == (variant == "clean") and after == expected
        if variant == "clean":
            removed = remove_bookmark(identifier)
            assert removed == 1
        assert lookup(database, identifier) is None
        return {"variant": variant, "bookmark_id": identifier, "save_status": save.status,
                "before_reload": {"ui_id": identifier, **before},
                "after_reload": {"ui_id": identifier if present else None, **after},
                "next_action": next_action, "save_submissions": 1, "cleanup_removed_row": bool(removed),
                "evidence": ["saved.png", "reloaded.png"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="Pinned Linkding checkout with built assets")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    source, output = args.source.resolve(), args.output.resolve()
    git = ["git", "-C", str(source)]
    if subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip() != REVISION:
        parser.error("Use the pinned Linkding revision")
    if subprocess.check_output([*git, "status", "--porcelain", "--untracked-files=no"], text=True).strip():
        parser.error("Use a checkout with unmodified tracked files")
    output.mkdir(parents=True)
    snapshot = output / "baseline.sqlite3"
    sys.path.insert(0, str(source))
    os.chdir(source)
    os.environ["DJANGO_SETTINGS_MODULE"] = "bookmarks.settings.dev"

    import django
    from django.conf import settings
    from django.contrib.auth import get_user_model
    from django.contrib.staticfiles.handlers import StaticFilesHandler
    from django.core.management import call_command
    from django.core.wsgi import get_wsgi_application
    from django.db import connections
    from django.utils.timezone import now

    settings.SECRET_KEY = secrets.token_urlsafe(32)
    settings.ALLOWED_HOSTS = ["127.0.0.1"]
    settings.DEBUG = False
    settings.LD_DISABLE_BACKGROUND_TASKS = True
    settings.DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": str(snapshot)}}
    django.setup()
    from bookmarks.models import Bookmark

    call_command("migrate", verbosity=0, interactive=False)
    password = secrets.token_urlsafe(24)
    owner = get_user_model().objects.create_user(USERNAME, password=password)
    sentinel = Bookmark.objects.create(owner=owner, title="Unrelated fixture", url="https://qa-fixture.invalid/unrelated",
                                       date_added=now(), date_modified=now())
    sentinel_state = lookup(snapshot, sentinel.id)
    assert sentinel_state is not None
    connections.close_all()

    def remove_fixture(identifier):
        try:
            _, counts = Bookmark.objects.filter(pk=identifier, owner_id=owner.id, url=BOOKMARK_URL).delete()
            return counts.get(Bookmark._meta.label, 0)
        finally:
            connections.close_all()

    app = StaticFilesHandler(get_wsgi_application())
    results = {"revision": REVISION, "trials": []}
    with ThreadPoolExecutor(max_workers=1) as db_worker, sync_playwright() as pw, \
            pw.chromium.launch(channel="chromium", headless=True) as browser:
        results["chromium_version"] = browser.version
        for repetition in (1, 2):
            for variant in ("clean", "lost"):
                folder = output / f"{variant}-{repetition}"
                folder.mkdir()
                database = folder / "fixture.sqlite3"
                copyfile(snapshot, database)
                connections.databases["default"]["NAME"] = str(database)
                row = trial(browser, app, folder, database,
                            lambda identifier: db_worker.submit(remove_fixture, identifier).result(), password, variant)
                assert lookup(database, sentinel.id) == sentinel_state
                results["trials"].append({**row, "repetition": repetition, "unrelated_record_preserved": True})
                (output / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
                print(variant, repetition, row["next_action"], flush=True)


if __name__ == "__main__":
    main()
