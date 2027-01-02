"""Replay reviewed read-only browser actions in clean browser contexts."""
from playwright.sync_api import Error

from .browser_actions import FunctionalBrowser, RecoverableAction
from .evaluators import browser_value, EvidenceUnavailable, matches, observation_ready, save_evidence
from .readiness import required_actions_completed, valid_trigger, wait_for_readiness
from .runner import BudgetExpired
from .storage import redact
from .workflow_contracts import BrowserAction


def replay_scope(origin, plan, rule):
    steps = {step.id: step for step in plan.steps}
    prior = set(list(steps)[:list(steps).index(rule) + 1])
    recorded = [event for event in origin.replay_actions if event["step"] in prior]
    if any(event["action"] == "submit" for event in recorded) or any(steps[id].needs_login for id in prior):
        return recorded, "Replay would repeat a submission or require authenticated state"
    if len(recorded) > 36:
        return recorded, "Replay action limit exceeded"
    return recorded, None


def replay_browser(origin, plan, rule):
    steps = {step.id: step for step in plan.steps}
    target = steps[rule]
    recorded, reason = replay_scope(origin, plan, rule)
    attempt = {"starting_state": "Fresh browser contexts at the reviewed start URL",
               "steps": [], "outcome": "INCONCLUSIVE"}
    if reason:
        return {**attempt, "reason": reason}
    replay = FunctionalBrowser(origin.config, origin.target, origin.board, origin.store, plan.request.sessions, {},
                               browser_read_origins=plan.request.browser_read_origins,
                               browser_graphql_reads=plan.request.browser_graphql_reads)
    replay.deadline = origin.deadline
    replay.browser = origin.browser
    contexts = []
    ready_observation = None
    completed = {}
    try:
        for session in plan.request.sessions:
            context = replay.browser.new_context(accept_downloads=False, service_workers="block",
                                   locale=origin.config.browser_locale)
            contexts.append(context)
            context.route("**/*", replay.route_request)
            replay.sessions[session] = context.new_page()
        for index, event in enumerate(recorded, start=1):
            replay.session(event["session"])
            step = steps[event["step"]]
            observation = replay.inspect(step)
            control = event["control"]
            ref = ""
            if control:
                candidates = [item.ref for item in observation.controls
                              if all(getattr(item, key) == value for key, value in control.items())]
                if not control["label"] or len(candidates) != 1:
                    raise RecoverableAction("Recorded control could not be uniquely resolved")
                ref, = candidates
            action = BrowserAction(action=event["action"], ref=ref, data_key=event["data_key"], checked=event["checked"])
            if action.action == "wait" and step.gate:
                replay.perform(action, plan.request.objective.test_data,
                               step.gate.value, step.gate.field, step.gate.match)
            else:
                replay.perform(action, plan.request.objective.test_data, step.expected, step.field, step.match)
            target_label = f" {control['label']}" if control else ""
            attempt["steps"].append(f"{action.action}{target_label} in {event['session']}")
            trigger = {"action": action.action, "control": control, "action_id": f"replay_{index}",
                       "data_key": action.data_key}
            step_actions = completed.setdefault(step.id, [])
            if (step.readiness and step.readiness.after_action is not None and valid_trigger(step.readiness, trigger)
                    and required_actions_completed(step.readiness, step_actions)):
                waited = wait_for_readiness(replay, step, trigger)
                ready_observation = {**(waited.observation or {}), "readiness": waited.evidence}
                if isinstance(waited.error, BudgetExpired):
                    raise waited.error
                if waited.error or not observation_ready(step, ready_observation):
                    return {**attempt, "reason": "Reviewed readiness conditions did not settle during replay"}
                if step.id == target.id:
                    break
                ready_observation = None
            step_actions.append(trigger)
        replay.session(target.session)
        if target.readiness and target.readiness.after_action is None:
            waited = wait_for_readiness(replay, target, None)
            ready_observation = {**(waited.observation or {}), "readiness": waited.evidence}
            if isinstance(waited.error, BudgetExpired):
                raise waited.error
            if waited.error:
                return {**attempt, "reason": "Readiness observation was interrupted during replay"}
        observation = ready_observation if ready_observation is not None else redact(
            replay.inspect(target).model_dump(mode="json"), origin.store.secret_values)
        previous = origin.board.diagnoses.get(rule, {}).get("replay", [])
        suffix = f"_{len(previous) + 1}" if previous else ""
        ref = save_evidence(origin.board, origin.store, "browser_evidence", f"replay_{rule}{suffix}", observation)
        if not observation_ready(target, observation):
            return {**attempt, "reason": "Reviewed readiness gate was not reached", "observation_ref": ref}
        actual = browser_value(target, observation)
        original = origin.board.assertions[rule].actual
        confirmed = not matches(target.expected, actual, target.match) and matches(original, actual, "equals")
        return {**attempt, "outcome": "REPRODUCED" if confirmed else "NOT_REPRODUCED",
                "actual": actual, "observation_ref": ref}
    except BudgetExpired:
        raise
    except (Error, RecoverableAction, EvidenceUnavailable) as exc:
        return {**attempt, "reason": type(exc).__name__}
    finally:
        for context in contexts:
            context.close()
