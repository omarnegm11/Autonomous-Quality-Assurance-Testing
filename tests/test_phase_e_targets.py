"""Development checks for additional first-party targets."""
import os

import pytest
from playwright.sync_api import sync_playwright
from sqlalchemy import create_engine

from phase_e_sites import DAY, booking, shopping
from qa_poc.config import ModelBrowserSettings, FixtureSettings
from qa_poc.experiments import PublicJob, run_public_job
from test_phase_c import plan, step

integration = pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires Chromium or PostgreSQL")


@integration
def test_shop_filter_sort_and_persistent_cart(monkeypatch):
    cfg = ModelBrowserSettings()
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(cfg.browsers_path.resolve()))
    with shopping() as url, sync_playwright() as browser_api:
        browser = browser_api.chromium.launch(channel="chromium")
        try:
            tab = browser.new_page()
            tab.goto(url)
            tab.get_by_role("button", name="Show stock").click()
            tab.get_by_role("status").get_by_text("In stock products").wait_for()
            tab.get_by_role("button", name="Sort by price").click()
            assert tab.get_by_text("Notebook, Pencil case, Satchel").is_visible()
            tab.get_by_role("button", name="Add notebook").click()
            assert tab.get_by_text("Notebook quantity: 1").is_visible()
            tab.get_by_label("Notebook quantity").select_option("2")
            tab.reload()
            assert tab.get_by_text("Notebook quantity: 2").is_visible()
        finally:
            browser.close()


@integration
def test_booking_browser_api_postgres_and_scoped_cleanup(tmp_path, monkeypatch):
    cfg = FixtureSettings()
    engine = create_engine(cfg.test_database_url.get_secret_value(), connect_args={"connect_timeout": 5})
    monkeypatch.setenv("QA_VERIFIER_PHASE_E", cfg.verifier_database_url.get_secret_value())
    marker = "fixture-phase-e-booking"
    script = []
    steps = [
        step("availability", "Slots available", ["click", "wait"]),
        step("review", f"Review booking for {DAY}", ["fill", "submit"], depends_on=["availability"]),
        step("booked", f"Booking confirmed: {DAY}", ["submit"], depends_on=["review"]),
    ]
    for assertion, actions in (
        ("availability", [("click", "Check availability", ""), ("wait", "", "")]),
        ("review", [("fill", "Test reference", "marker"), ("submit", "Review booking", "")]),
        ("booked", [("submit", "Place booking", "")]),
    ):
        script.extend({"step": assertion, "action": action, "label": label, "data_key": key}
                      for action, label, key in [*actions, ("check", "", "")])
    try:
        with booking(engine) as (url, profile, read):
            profile["checks"].append({"id": "db-booking-count", "layer": "database",
                "row_count": True, "run_marker": True, "table": profile["checks"][-1]["table"],
                "key_column": "marker", "expected": "one", "depends_on": ["booked"]})
            reviewed = plan(url, steps, data={"marker": marker})
            job = PublicJob.model_validate({"trial": "booking-local", "mode": "fixed", "fixed": script,
                                            "launch": {"approved": True, "plan": reviewed.model_dump(),
                                                       "verification": profile}})
            result, _ = run_public_job(job, cfg.model_copy(update={"runs_dir": tmp_path / "runs"}),
                                       tmp_path / "booking-attempt.json")
            assert {a["rule_id"]: a["outcome"] for a in result["assertions"]} == dict.fromkeys(
                ["availability", "review", "booked", "api-day", "db-day", "db-booking-count"], "PASS")
            assert result["cleanup"]["application_data"]["removal_verified"]
            assert not read(result["run_id"]) and read("unrelated")
    finally:
        engine.dispose()


@integration
def test_library_reservation_validation_and_preferences(monkeypatch):
    from phase_c_sites import functional_site

    cfg = ModelBrowserSettings()
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(cfg.browsers_path.resolve()))
    with functional_site("library") as (url, counts, submitted), sync_playwright() as browser_api:
        browser = browser_api.chromium.launch(channel="chromium")
        try:
            tab = browser.new_page()
            tab.goto(url)
            tab.get_by_role("link", name="Reserve a book").click()
            assert tab.get_by_role("heading", name="Book reservation").is_visible()
            tab.get_by_role("button", name="Confirm reservation").click()
            assert tab.get_by_role("status").inner_text() == "Reader name is required"
            assert counts["/reserve"] == 0
            tab.get_by_label("Reader name").fill("Fixture reader")
            tab.get_by_label("Pickup branch").select_option("North")
            tab.get_by_label("Send reminder").check()
            tab.get_by_role("button", name="Confirm reservation").click()
            assert tab.get_by_text("Pickup branch: North").is_visible()
            assert tab.get_by_text("Reminder: enabled").is_visible()
            assert len(submitted) == 1
        finally:
            browser.close()


@integration
def test_booking_native_date_and_invalid_availability(tmp_path):
    cfg = FixtureSettings()
    engine = create_engine(cfg.test_database_url.get_secret_value(), connect_args={"connect_timeout": 5})
    try:
        with booking(engine) as (url, _, _):
            reviewed = plan(url, [
                step("invalid", "Date is outside the booking window", ["fill", "click", "wait"]),
                step("eligible", f"Selected date: {DAY}", ["fill"], depends_on=["invalid"]),
            ], data={"early": "2030-03-14", "valid": DAY})
            job = PublicJob.model_validate({
                "trial": "booking-dates", "mode": "fixed", "launch": {"approved": True, "plan": reviewed.model_dump()},
                "fixed": [
                    {"step": "invalid", "action": "fill", "label": "Booking date", "data_key": "early"},
                    {"step": "invalid", "action": "click", "label": "Check availability"},
                    {"step": "invalid", "action": "wait"}, {"step": "invalid", "action": "check"},
                    {"step": "eligible", "action": "fill", "label": "Booking date", "data_key": "valid"},
                    {"step": "eligible", "action": "check"},
                ],
            })
            result, _ = run_public_job(job, cfg.model_copy(update={"runs_dir": tmp_path / "runs"}),
                                       tmp_path / "dates-attempt.json")
            assert [(a["rule_id"], a["outcome"]) for a in result["assertions"]] == [
                ("invalid", "PASS"), ("eligible", "PASS")]
    finally:
        engine.dispose()


@integration
def test_first_party_drafts_run_fixed_against_fresh_clean_fixtures(tmp_path, monkeypatch):
    from pathlib import Path
    from test_phase_d import application
    from phase_c_sites import functional_site
    from qa_poc.experiments import load
    from scripts.phase_e_public_drafts import drafts

    cfg = FixtureSettings()
    engine = create_engine(cfg.test_database_url.get_secret_value(), connect_args={"connect_timeout": 5})
    monkeypatch.setenv("QA_VERIFIER_PHASE_E", cfg.verifier_database_url.get_secret_value())
    monkeypatch.setenv("QA_BROWSER_LIBRARY_USER", "reader@example.test")
    monkeypatch.setenv("QA_BROWSER_LIBRARY_PASSWORD", "demo-pass")
    monkeypatch.setenv("QA_VERIFIER_DISPATCH", cfg.verifier_database_url.get_secret_value())
    matrix = load(Path("docs/phase-e-matrix.json"))
    cfg = cfg.model_copy(update={"runs_dir": tmp_path / "runs"})
    try:
        factories = {"library": lambda: functional_site("library"), "shopping": shopping,
                     "booking": lambda: booking(engine), "dispatch": lambda: application("dispatch", engine, {})}
        controlled = [target for target in matrix["targets"] if not target["independent"]]
        assert {target["id"] for target in controlled} == set(factories)
        for target in controlled:
            name = target["id"]
            for case in target["cases"]:
                with factories[name]() as deployment:
                    url = deployment if name == "shopping" else deployment[0]
                    profile = deployment[1] if name == "booking" else None
                    dispatch = deployment[1] if name == "dispatch" else None
                    if dispatch:
                        dispatch["database_url_env"] = "QA_VERIFIER_DISPATCH"
                        dispatch["checks"] = dispatch["checks"][:2]
                    case_id = case["id"]
                    _, launch, fixed = next(row for row in drafts(matrix, {name: url}, profile, dispatch)
                                            if row[0] == case_id)
                    assert launch["approved"] is False
                    launch["approved"] = True
                    job = PublicJob.model_validate({"trial": case_id, "mode": "fixed", "launch": launch, "fixed": fixed})
                    result, folder = run_public_job(job, cfg, tmp_path / (case_id + ".json"))
                    assert all(a["outcome"] == "PASS" for a in result["assertions"]), case_id
                    if case_id in {"booking-cross-layer-cleanup", "dispatch-cleanup", "dispatch-cross-layer"}:
                        from qa_poc.experiments import backed_removal
                        assert backed_removal(folder, result)
    finally:
        engine.dispose()
