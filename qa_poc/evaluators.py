"""Shared deterministic evidence evaluation."""
from urllib.parse import urlsplit

from .contracts import EvidenceRecord
from .schemas import now


class EvidenceUnavailable(ValueError):
    pass


def value_at(data, path):
    for part in path:
        if isinstance(part, str) and isinstance(data, dict) and part in data:
            data = data[part]
        elif type(part) is int and isinstance(data, list) and 0 <= part < len(data):
            data = data[part]
        else:
            raise EvidenceUnavailable("Configured evidence path is missing")
    return data


def matches(expected, actual, comparator):
    if comparator == "contains":
        return isinstance(expected, str) and isinstance(actual, str) and expected in actual
    if comparator in {"contains_all", "in_order"}:
        if not isinstance(actual, str) or not isinstance(expected, list) or not expected:
            return False
        position = 0
        for fragment in expected:
            index = actual.find(fragment, position)
            if index < 0:
                return False
            if comparator == "in_order":
                position = index + len(fragment)
        return True
    if type(expected) is not type(actual):
        return False
    if isinstance(expected, list):
        return len(expected) == len(actual) and all(matches(a, b, "equals") for a, b in zip(expected, actual))
    if isinstance(expected, dict):
        return expected.keys() == actual.keys() and all(matches(v, actual[k], "equals") for k, v in expected.items())
    return expected == actual


def observation_ready(step, data):
    if step.readiness is not None:
        from .readiness import readiness_proven
        return readiness_proven(step, data)
    if step.gate is None:
        return True
    gate = step.gate
    value = urlsplit(data["url"]).path if gate.field == "path" else data[gate.field]
    return bool(value.strip()) if gate.match == "nonempty" else matches(gate.value, value, gate.match)


def browser_value(step, data):
    if step.text_region and data.get("text_region_state") != "complete":
        raise EvidenceUnavailable("The reviewed text region is missing or ambiguous")
    if step.field == "visible_control":
        if not isinstance(data.get("controls"), list):
            raise EvidenceUnavailable("A control observation is required")
        if any(control["label"] == step.expected for control in data["controls"]):
            return step.expected
        if "controls" in data.get("truncated_projections", []):
            raise EvidenceUnavailable("Control observations were truncated")
        return ""
    if step.field != "table_rows":
        actual = data[step.field]
        if (step.match in {"contains_all", "in_order"}
                and "visible_text" in data.get("truncated_projections", [])
                and not matches(step.expected, actual, step.match)):
            raise EvidenceUnavailable("The visible text was truncated before all fragments could be verified")
        return actual
    table = data.get("table")
    if not table or table["state"] != "complete" or table["columns"] != step.table.columns:
        raise EvidenceUnavailable("A complete, unambiguous table projection is required")
    rows = table["rows"]
    if len(rows) > step.table.max_rows or any(len(row) != len(step.table.columns) for row in rows):
        raise EvidenceUnavailable("Table evidence does not match the reviewed projection")
    return rows


def save_evidence(board, store, category, action_id, payload):
    ref = store.write(f"{category}/{action_id}.json", payload)
    board.evidence.append(EvidenceRecord(action_id=action_id, kind=category,
                                         artifact=ref, captured_at=now()))
    return ref
