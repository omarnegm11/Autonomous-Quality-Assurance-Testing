"""Check benchmark inputs offline using the project's runtime models."""

import argparse
import csv
import json
import re
from pathlib import Path

from qa_poc.contracts import AssertionSpec, Capability, TestPlan
from qa_poc.deep_contracts import VerificationProfile
from qa_poc.workflow_contracts import ReviewedWorkflow, WorkflowRequest

ROOT = Path(__file__).resolve().parent


def rows(filename):
    with (ROOT / filename).open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def unique(records, key):
    index = {row[key]: row for row in records}
    if len(index) != len(records):
        raise ValueError(f"Duplicate {key}")
    return index


def require(condition, message):
    if not condition:
        raise ValueError(message)


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    sites = unique(rows("websites.csv"), "site_id")
    cases = unique(rows("test-scenarios.csv"), "case_id")
    scores = unique(rows("scoring.csv"), "case_id")
    coverage = unique(rows("agent-coverage.csv"), "case_id")
    require(len(sites) == 10, "Expected ten external apps")
    require({r["site_id"] for r in cases.values()} == sites.keys(), "Every site needs a case")
    require(coverage.keys() == scores.keys() == cases.keys(),
            "Coverage and score rows must match the case index")
    for site in sites.values():
        require(re.fullmatch(r"[0-9a-f]{40}", site["resolved_commit"]), "Missing pinned commit")
        require(site["pinned_source"].endswith(site["resolved_commit"]), "Pinned source differs")
    env_text = (ROOT / ".env.example").read_text(encoding="utf-8")
    declared = set(re.findall(r"^([A-Z][A-Z_0-9]+)=$", env_text, flags=re.MULTILINE))
    expected_env = set()
    profile_count = 0
    credential_count = 0
    for case_id, row in cases.items():
        request = WorkflowRequest.model_validate_json((ROOT / row["request_json"]).read_bytes())
        plan = ReviewedWorkflow.model_validate_json((ROOT / row["plan_json"]).read_bytes())
        require(plan.request == request, f"{case_id}: plan and request differ")
        require(request.target.url.host == "127.0.0.1", f"{case_id}: expected a loopback target")
        site = sites[row["site_id"]]
        require(row["priority"] == scores[case_id]["priority"] == site["priority"],
                f"{case_id}: priority mismatch")
        if row["fixture"] == "clean":
            canonical = WorkflowRequest.model_validate({
                "target": {"url": site["local_url"]},
                "objective": request.objective,
            }).target
            require(request.target == canonical, f"{case_id}: target and site differ")
        login_sessions = {step.session for step in plan.steps if step.needs_login}
        refs = {}
        if row["credentials_json"]:
            credential_count += 1
            refs = json.loads((ROOT / row["credentials_json"]).read_text(encoding="utf-8"))
        require(set(refs) == login_sessions, f"{case_id}: login steps need matching credential references")
        for ref in refs.values():
            require(set(ref) == {"username", "password"}, f"{case_id}: incorrect credential aliases")
            expected_env.update(ref.values())
        for step in plan.steps:
            if step.needs_login:
                require("submit" in step.actions, f"{case_id}: login is missing a submit action")
        if row["verification_json"]:
            profile_count += 1
            profile = VerificationProfile.model_validate_json((ROOT / row["verification_json"]).read_bytes())
            assertions = plan.assertion_plan().assertions
            for check in profile.checks:
                assertions.append(AssertionSpec(
                    rule_id=check.id,
                    workflow_id=check.layer,
                    expected=check.status if getattr(check, "status_only", False) else check.expected,
                    depends_on=check.depends_on,
                    required_capabilities={Capability(check.layer)},
                ))
            TestPlan(objective=request.objective, assertions=assertions)
            if profile.source:
                require(profile.source.hints.keys() <= {item.rule_id for item in assertions},
                        f"{case_id}: source hint has no matching assertion")
            require(profile.browser_sessions() <= refs.keys(), f"{case_id}: API session is missing credentials")
            expected_env.update(filter(None, [profile.api_token_env, profile.database_url_env]))
    require(expected_env == declared, "Environment template and configuration references differ")
    print(f"Validated {len(sites)} sites, {len(cases)} requests and plans, "
          f"{profile_count} verification profiles, {credential_count} credential maps, "
          f"and {len(scores)} scoring rows. Live status is unchanged.")


if __name__ == "__main__":
    main()
