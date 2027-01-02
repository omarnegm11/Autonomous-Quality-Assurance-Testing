"""Evaluate reviewed readiness signals without reading the expected assertion value."""
from dataclasses import dataclass
import hashlib
import json
import time
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error, TimeoutError

from .runner import BudgetExpired
from .storage import redact

POLL_MS = 100
MAX_SAMPLES = 51


def session_proof(name):
    return "session-" + hashlib.sha256(name.encode()).hexdigest()


def matches_control(target, control):
    return not target or (isinstance(control, dict) and control.get("label") == target.name
                          and (target.role is None or control.get("role") == target.role)
                          and (target.form is None or control.get("form") == target.form))


def valid_trigger(policy, trigger):
    if policy.after_action is None:
        return trigger is None
    return bool(trigger and trigger.get("action") == policy.after_action
                and matches_control(policy.after_control, trigger.get("control")))


def matches_required_action(item, event):
    return (event.get("action") == item.action and matches_control(item.control, event.get("control"))
            and (item.data_key is None or item.data_key == event.get("data_key")))


def matched_required_actions(policy, actions):
    """Return the successful events that match the ordered prerequisite prefix."""
    remaining = iter(actions)
    matched = []
    for item in policy.prerequisites:
        event = next((event for event in remaining if matches_required_action(item, event)), None)
        if event is None:
            break
        matched.append(event)
    return matched


def required_actions_completed(policy, actions):
    return len(matched_required_actions(policy, actions)) == len(policy.prerequisites)


def readiness_signals(policy, data):
    signals = []
    truncated = data.get("truncated_projections", [])
    for condition in policy.conditions:
        if condition.kind == "loading_complete":
            signal = "ready" if data.get("document_ready") is True and data.get("loading") is False else "loading"
        elif condition.kind == "location":
            url = urlsplit(data.get("url", ""))
            query = parse_qs(url.query)
            signal = ("ready" if url.path == condition.path and
                      all(query.get(key) == [value] for key, value in condition.query.items()) else "location_unreached")
        elif condition.kind in {"control_enabled", "control_absent"}:
            controls = [control for control in data["controls"] if matches_control(condition, control)]
            if "controls" in truncated:
                signal = "control_scope_truncated"
            elif condition.kind == "control_absent":
                signal = "control_present" if controls else "ready"
            elif len(controls) != 1:
                signal = "control_missing" if not controls else "control_ambiguous"
            else:
                signal = "control_disabled" if controls[0]["disabled"] else "ready"
        else:
            if condition.field == "table_rows":
                table = data.get("table")
                value = table["rows"] if table and table["state"] == "complete" else None
            elif condition.field not in truncated:
                value = data.get(condition.field, "").strip()
            else:
                value = None
            if value is None or (not value and not condition.allow_empty):
                signal = "result_unavailable"
            else:
                fingerprint = hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()
                signal = f"value:{fingerprint}"
        signals.append(signal)
    return signals


def unmet_conditions(policy, samples):
    if not samples:
        return [f"{condition.kind}:not_observed" for condition in policy.conditions]
    unmet = []
    for index, condition in enumerate(policy.conditions):
        signal = samples[-1]["signals"][index]
        if signal.startswith("value:") and condition.kind == "stable_result":
            first = samples[-1]["ms"]
            for sample in reversed(samples[:-1]):
                if sample["signals"][index] != signal:
                    break
                first = sample["ms"]
            if samples[-1]["ms"] - first < condition.quiet_ms:
                unmet.append(f"{condition.kind}:{condition.field}:quiet_interval")
        elif signal != "ready" or condition.kind == "stable_result":
            subject = getattr(condition, "name", None) or getattr(condition, "field", None)
            unmet.append(":".join(part for part in (condition.kind, subject, signal) if part))
    return unmet


def readiness_proven(step, data):
    policy = step.readiness
    proof = data.get("readiness")
    if not isinstance(proof, dict):
        return False
    samples = proof.get("samples", [])
    trigger = proof.get("trigger")
    if ((trigger is not None and not isinstance(trigger, dict)) or not valid_trigger(policy, trigger)
            or not isinstance(samples, list) or not 1 <= len(samples) <= MAX_SAMPLES):
        return False
    previous = -1
    for sample in samples:
        if not isinstance(sample, dict):
            return False
        ms = sample.get("ms")
        if type(ms) is not int or not previous < ms <= policy.timeout_ms:
            return False
        signals = sample.get("signals")
        if (not isinstance(signals, list) or len(signals) != len(policy.conditions)
                or any(not isinstance(signal, str) for signal in signals)):
            return False
        previous = ms
    return samples[-1]["signals"] == readiness_signals(policy, data) and not unmet_conditions(policy, samples)


@dataclass
class ReadinessWait:
    observation: dict | None
    evidence: dict
    error: BudgetExpired | Error | None = None


def wait_for_readiness(browser, step, trigger, *, policy=None):
    policy = policy or step.readiness
    start = time.monotonic()
    deadline = start + policy.timeout_ms / 1000
    samples = []
    observation = error = None
    last_read_timed_out = False
    while len(samples) < MAX_SAMPLES and time.monotonic() < deadline:
        try:
            sample = browser.readiness_sample(step, deadline - time.monotonic())
            observation = redact(sample.model_dump(mode="json"), browser.store.secret_values)
        except TimeoutError:
            last_read_timed_out = True
            ms = int((time.monotonic() - start) * 1000)
            if ms <= policy.timeout_ms and (not samples or ms > samples[-1]["ms"]):
                # A stalled observation breaks the evidence for a continuous quiet interval.
                samples.append({"ms": ms, "signals": ["sample_unavailable"] * len(policy.conditions)})
            continue
        except (BudgetExpired, Error) as exc:
            error = exc
            break
        last_read_timed_out = False
        ms = int((time.monotonic() - start) * 1000)
        if ms > policy.timeout_ms:
            break
        samples.append({"ms": ms, "signals": readiness_signals(policy, observation)})
        if not unmet_conditions(policy, samples):
            break
        time.sleep(max(0, min(POLL_MS / 1000, deadline - time.monotonic(), browser.deadline - time.monotonic())))
    if error is None:
        try:
            browser.check_stop()
        except BudgetExpired as exc:
            error = exc
    if error is None and last_read_timed_out:
        error = TimeoutError("Readiness observation exceeded its bound")
    return ReadinessWait(observation, {"trigger": trigger, "samples": samples,
                                       "elapsed_ms": int((time.monotonic() - start) * 1000),
                                       "unmet": unmet_conditions(policy, samples)}, error)
