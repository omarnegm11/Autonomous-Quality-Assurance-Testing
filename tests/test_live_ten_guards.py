import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from phase_e_sites import serve
from qa_poc.browser_actions import FunctionalBrowser
from qa_poc.browser_workflow import run_reviewed_workflow
from qa_poc.experiments import backed_readiness_trigger, FixedAction, FixedChooser
from qa_poc.workflow_contracts import BrowserGraphQLRead, ReviewedWorkflow, graphql_read_key, origin
from test_phase_c import config


@pytest.mark.parametrize("case", [
    "todomvc-shell", "linkding-bookmark", "reveal-next", "freshrss-category", "bookstack-book", "wikijs-page",
])
def test_reviewed_trial_cannot_credit_a_skipped_action(tmp_path, case):
    path = Path(__file__).resolve().parents[1] / "testing-benchmark" / "workflows" / f"{case}.plan.json"
    plan = ReviewedWorkflow.model_validate_json(path.read_bytes())
    for step in plan.steps:
        policy = step.readiness
        if not policy or not policy.after_action:
            continue

        def event(index, action, control, data_key=""):
            action_id = f"action_{index:04}"
            identity = {"label": control.name, "role": control.role, "form": control.form} if control else None
            evidence = dict(action=action, action_id=action_id, session=step.session, data_key=data_key,
                            control=identity)
            return {"proposal": {"goal_id": step.id, "tool": action, "arguments": evidence},
                    "result": {"action_id": action_id, "ok": True}}

        events = [event(index, requirement.action, requirement.control, requirement.data_key or "")
                  for index, requirement in enumerate(policy.prerequisites, 1)]
        events.append(event(len(events) + 1, policy.after_action, policy.after_control))
        artifact = {"readiness": {"trigger": events[-1]["proposal"]["arguments"]}}
        check = {"action_id": "action_0099"}
        trace = tmp_path / "tool_events.jsonl"

        def score(rows):
            trace.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            return backed_readiness_trigger(tmp_path, step, artifact, check)

        assert score(events)
        for index in range(len(events)):
            assert not score(events[:index] + events[index + 1:])
        events[0]["proposal"]["arguments"] = {**events[0]["proposal"]["arguments"], "session": "other"}
        assert not score(events)


def test_graphql_read_permission_requires_exact_same_origin_selections():
    read = BrowserGraphQLRead(path="/graphql", query="{ authentication { activeStrategies { key } } }")
    url = "http://127.0.0.1:8915/graphql"
    browser = SimpleNamespace(allowed_origin=origin(url),
                              browser_graphql_reads={(read.path, graphql_read_key(read.query), ())})

    def allowed(payload, target=url):
        request = SimpleNamespace(url=target, method="POST", resource_type="fetch",
                                  headers={"content-type": "application/json"}, post_data=json.dumps(payload))
        return FunctionalBrowser.is_reviewed_graphql_read(browser, request)

    read_payload = {"query": read.query, "variables": {}}
    assert allowed([read_payload])
    assert allowed([{**read_payload, "extensions": {}}])
    assert not allowed({**read_payload, "extensions": {"persistedQuery": {"version": 1}}})
    assert not allowed([read_payload, {"query": "mutation { update }"}])
    assert not allowed({"query": "{ authentication { activeStrategies { key logo } } }"})
    assert not allowed(read_payload, url + "?extra=1")
    assert not allowed(read_payload, url.replace("8915", "8916"))
    with pytest.raises(ValueError, match="exactly one"):
        BrowserGraphQLRead(path="/graphql", query="{ item } mutation { change }")


@pytest.mark.skipif(os.getenv("QA_INTEGRATION") != "1", reason="Requires Chromium")
@pytest.mark.parametrize("omitted,filtered_heading,outcome,issue", [
    pytest.param("click", "Existing item", "INCONCLUSIVE", "readiness_trigger_missing", id="missing-click"),
    pytest.param("reload", "Existing item", "INCONCLUSIVE", "readiness_trigger_missing", id="missing-reload"),
    pytest.param(None, None, "INCONCLUSIVE", "text_evidence_unavailable", id="missing-observation"),
    pytest.param(None, "Existing item", "PASS", None, id="clean"),
    pytest.param(None, "Unexpected item", "FAIL", "assertion_mismatch", id="observed-mismatch"),
])
def test_reviewed_result_distinguishes_incomplete_execution_from_mismatch(tmp_path, omitted, filtered_heading,
                                                                      outcome, issue):
    def render(method, path, query, data, headers):
        heading = filtered_heading if query.get("filter") == ["fixture"] else "Existing item"
        result = f'<h1 id="result">{heading}</h1>' if heading else ""
        return 200, f'<!doctype html>{result}<a href="/?filter=fixture">Show fixture</a>', {}

    with serve(render) as url:
        plan = ReviewedWorkflow.model_validate({
            "request": {"target": {"url": url}, "objective": {"description": "Verify after filter and reload",
                        "expected_outcomes": ["Existing item"]}},
            "steps": [{"id": "content", "goal": "Open the filter and reload", "expected": "Existing item",
                       "text_region": "h1#result", "match": "equals",
                       "actions": ["click", "reload", "check"], "readiness": {
                           "after_action": "reload",
                           "prerequisites": [{"action": "click", "control": {"name": "Show fixture", "role": "link"}}],
                           "conditions": [{"kind": "location", "path": "/", "query": {"filter": "fixture"}}],
                       }}],
        })
        actions = [FixedAction(step="content", action="click", label="Show fixture", role="link"),
                   FixedAction(step="content", action="reload"), FixedAction(step="content", action="check")]
        chooser = FixedChooser(action for action in actions if action.action != omitted)
        report, _ = run_reviewed_workflow(config(tmp_path), plan, chooser=chooser)
    assert report["assertions"][0]["outcome"] == outcome
    assert {row["code"] for row in report["issues"]} == ({issue} if issue else set())
    if outcome == "FAIL":
        finding, = report["bug_candidates"]
        assert finding["evidence_level"] == "OBSERVED_MISMATCH"
        assert finding["root_cause_status"] == "UNCONFIRMED"
    else:
        assert report["bug_candidates"] == []
