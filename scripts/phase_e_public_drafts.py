"""Generate unapproved public development drafts from first-party fixture behavior.

The outputs still require human approval and an evaluator assignment. This tool
never reads truth or starts a browser. Keep it out of the deployment runner.
"""
import argparse
from pathlib import Path

from qa_poc.experiments import PublicJob, load, write

DAY = "2030-03-15"
LIBRARY_ACCOUNT = {"member": {"username": "QA_BROWSER_LIBRARY_USER", "password": "QA_BROWSER_LIBRARY_PASSWORD"}}


def case_step(id, expected, actions, *, path=None, status=False, **fields):
    result = {"id": id, "goal": fields.pop("goal", expected), "expected": expected,
              "actions": list(dict.fromkeys(action[0] for action in actions)), **fields}
    if path:
        result["gate"] = {"field": "path", "value": path}
    if status:
        result["gate"] = {"field": "status_text", "match": "nonempty"}
    fixed = [dict(step=id, action=row[0], label=row[1] if len(row) > 1 else "",
                  data_key=row[2] if len(row) > 2 else "") for row in actions]
    return result, fixed


CHECK = ("check",)
WAIT = ("wait",)
HOME_FORM = ("click", "Reserve a book")
RESERVE = ("submit", "Confirm reservation")
NOTEBOOK = ("click", "Add notebook")
QUANTITY = ("select", "Notebook quantity", "quantity")
REVIEW = ("submit", "Review booking")
REFERENCE = ("fill", "Test reference", "marker")


def library():
    form = [case_step("form", "Book reservation", [HOME_FORM, CHECK], path="/reservation")]
    reservation = [HOME_FORM, ("fill", "Reader name", "reader")]
    login = [case_step("member", "Library member welcome",
                       [("click", "Member sign in"), ("fill", "Member ID", "username"),
                        ("fill", "PIN", "password"), ("submit", "Enter library"), CHECK],
                       path="/login", needs_login=True, session="member"),
             case_step("guest", "Signed out", [("click", "Session state"), CHECK], path="/session",
                       session="guest", depends_on=["member"])]
    return {
        "library-reservation-form": (form, {}),
        "library-branch-choice": ([case_step("branch", "Pickup branch: North",
                                    [*reservation, ("select", "Pickup branch", "branch"), RESERVE, CHECK],
                                    path="/reserve")], {"reader": "Fixture Reader", "branch": "North"}),
        "library-reminder": ([case_step("reminder", "Reminder: enabled",
                               [*reservation, ("toggle", "Send reminder"), RESERVE, CHECK],
                               path="/reserve")], {"reader": "Fixture Reader"}),
        "library-required-name": ([case_step("required", "Reader name is required",
                                    [HOME_FORM, RESERVE, CHECK], status=True)], {}),
        "library-session-isolation": (login, {}),
    }


def shopping():
    return {
        "shopping-filtered": ([case_step("stock", "In stock products",
                                [("click", "Show stock"), WAIT, CHECK], status=True)], {}),
        "shopping-sort": ([case_step("sort", "Notebook, Pencil case, Satchel",
                            [("click", "Sort by price"), CHECK])], {}),
        "shopping-add": ([case_step("add", "Notebook quantity: 1", [NOTEBOOK, CHECK])], {}),
        "shopping-quantity": ([case_step("quantity", "Notebook quantity: 2",
                                [NOTEBOOK, QUANTITY, CHECK])], {"quantity": "2"}),
        "shopping-reload": ([case_step("set_quantity", "Notebook quantity: 2", [NOTEBOOK, QUANTITY, CHECK]),
                             case_step("reload", "Notebook quantity: 2", [("reload",), CHECK],
                                       depends_on=["set_quantity"])], {"quantity": "2"}),
    }


def booking():
    lookup = ("click", "Check availability")
    # The clean fixture's default already equals DAY. Use a different date as the reviewed start transition.
    choose_date = [("fill", "Booking date", "early"), ("fill", "Booking date", "date"), CHECK]
    review = case_step("review", f"Review booking for {DAY}", [REFERENCE, REVIEW, CHECK], path="/review")
    return {
        "booking-choose-date": ([case_step("date", f"Selected date: {DAY}", choose_date, status=True)],
                                {"early": "2030-03-14", "date": DAY}),
        "booking-invalid-date": ([case_step("invalid", "Date is outside the booking window",
                                   [("fill", "Booking date", "early"), lookup, WAIT, CHECK],
                                   goal="Check availability for the earlier test date")], {"early": "2030-03-14"}),
        "booking-delayed-availability": ([case_step("availability", "Slots available",
                                           [lookup, WAIT, CHECK], status=True)], {}),
        "booking-review": ([review], {"marker": "fixture-review"}),
        "booking-cross-layer-cleanup": ([review, case_step("booked", f"Booking confirmed: {DAY}",
                                         [("submit", "Place booking"), CHECK], path="/reserve",
                                         depends_on=["review"])], {"marker": "fixture-reservation"}),
    }


def dispatch():
    opened = case_step("opened", "Test reference", [("click", "Open request"), CHECK], path="/create")
    created = case_step("created", "Request saved", [REFERENCE, ("submit", "Save test request"), CHECK],
                        depends_on=["opened"])
    return {
        "dispatch-status": ([case_step("service", "Dispatch review delayed",
                                        [("click", "Service status"), CHECK], path="/status")], {}),
        "dispatch-reload": ([case_step("reloaded", "Open request", [("reload",), CHECK])], {}),
        "dispatch-form": ([opened], {}),
        "dispatch-cross-layer": ([opened, created], {"marker": "synthetic"}),
        "dispatch-cleanup": ([case_step("created", "Request saved", [("click", "Open request"), REFERENCE,
                              ("submit", "Save test request"), CHECK])], {"marker": "synthetic"}),
    }


def drafts(matrix, urls, booking_profile, dispatch_profile=None, *, upgrade_coverage=False):
    definitions = {**library(), **shopping(), **booking()}
    if urls.get("dispatch"):
        definitions.update(dispatch())
    cases = {case["id"]: (target["id"], case) for target in matrix["targets"] for case in target["cases"]}
    for key, (steps, data) in definitions.items():
        target, case = cases[key]
        plan, fixed = zip(*steps, strict=True)
        names = list(dict.fromkeys(step.get("session", "default") for step in plan))
        if not urls.get(target):
            continue
        launch = {"name": "Reviewed functional QA", "approved": True, "plan": {
            "request": {"target": {"url": urls[target]}, "sessions": names,
                        "allow_submit": any("submit" in step["actions"] for step in plan),
                        "objective": {"description": case["objective"], "test_data": data,
                                      "expected_outcomes": [step["expected"] for step in plan]}},
            "steps": list(plan),
        }}
        if key in {"dispatch-cross-layer", "dispatch-cleanup"}:
            if not dispatch_profile:
                raise ValueError("Supply a reviewed dispatch profile")
            launch["verification"] = dispatch_profile
        if key == "library-session-isolation":
            launch["credentials"] = LIBRARY_ACCOUNT
        if key == "booking-cross-layer-cleanup":
            launch["verification"] = booking_profile
        if upgrade_coverage:
            requirements = [{"id": row["id"], "outcome_index": index, "check_ids": [row["id"]]}
                            for index, row in enumerate(plan)]
            requirements[-1]["check_ids"].extend(
                check["id"] for check in (launch.get("verification") or {}).get("checks", []))
            launch["plan"]["requirements"] = requirements
        script = [action for group in fixed for action in group]
        validated = PublicJob.model_validate({"trial": "draft", "mode": "fixed", "launch": launch, "fixed": script})
        result = validated.launch.model_dump(mode="json")
        result["approved"] = False
        yield key, result, script


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, default=Path("docs/phase-e-matrix.json"))
    for target in ("dispatch", "library", "shopping", "booking"):
        parser.add_argument(f"--{target}-url")
    parser.add_argument("--booking-profile", type=Path)
    parser.add_argument("--dispatch-profile", type=Path)
    parser.add_argument("--upgrade-coverage", action="store_true",
                        help="Map browser and configured deep checks for version-two candidate review")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    urls = {key: getattr(args, key + "_url") for key in ("dispatch", "library", "shopping", "booking")}
    if not any(urls.values()) or any(bool(urls[t]) != bool(getattr(args, t + "_profile")) for t in ("dispatch", "booking")):
        parser.error("Supply at least one target URL and matching profiles for dispatch and booking")
    items = list(drafts(load(args.matrix), urls, load(args.booking_profile) if args.booking_profile else None,
                        load(args.dispatch_profile) if args.dispatch_profile else None, upgrade_coverage=args.upgrade_coverage))
    args.output.mkdir(parents=True)
    for case, launch, script in items:
        write(args.output / (case + ".json"), {"launch": launch, "fixed_review_only": script})
    print(f"Wrote {len(items)} unapproved draft plans.")


if __name__ == "__main__":
    main()
