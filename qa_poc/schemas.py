from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field

from .contracts import (AssertionSpec, Capability, EvidenceRecord, ExecutionStatus, IssueCategory, Role,
                        RunIssue, TargetProfile, TestPlan)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Outcome(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    BLOCKED = "BLOCKED"
    INCONCLUSIVE = "INCONCLUSIVE"


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent: Role
    goal_id: str
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(min_length=1, max_length=1200)


class ToolResult(BaseModel):
    ok: bool
    action_id: str
    observation: dict[str, Any]
    evidence_refs: list[str] = Field(default_factory=list)


class Check(BaseModel):
    rule_id: str
    workflow_id: str
    outcome: Outcome
    expected: Any
    actual: Any
    evidence_refs: list[str] = Field(default_factory=list)
    action_id: str = ""


class Message(BaseModel):
    sender: Role
    performative: Literal["inform", "request", "complete"] = "inform"
    run_id: str
    event: str
    record: dict[str, Any] = Field(default_factory=dict)
    pending_checks: list[str] = Field(default_factory=list)


class Blackboard(BaseModel):
    run_id: str
    mode: str
    target_rules: list[str] = Field(default_factory=list)
    app_version: str = ""
    source_commit: str = ""
    source_verified: bool = False
    started_at: str = Field(default_factory=now)
    rules: dict[str, Any] = Field(default_factory=dict)
    goals: list[str] = Field(default_factory=list)
    assertion_specs: dict[str, AssertionSpec] = Field(default_factory=dict)
    target: TargetProfile | None = None
    plan: TestPlan | None = None
    capabilities: set[Capability] = Field(default_factory=set)
    evidence: list[EvidenceRecord] = Field(default_factory=list)
    coverage: list[str] = Field(default_factory=list)
    observations: list[dict[str, Any]] = Field(default_factory=list)
    identities: list[str] = Field(default_factory=list)
    session_refs: dict[str, str] = Field(default_factory=dict)
    records: dict[int, dict[str, Any]] = Field(default_factory=dict)
    action_history: list[dict[str, Any]] = Field(default_factory=list)
    pending_checks: list[str] = Field(default_factory=list)
    reservations: dict[str, str] = Field(default_factory=dict)
    run_owned_ids: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    failures: list[str] = Field(default_factory=list)
    diagnoses: dict[str, dict[str, Any]] = Field(default_factory=dict)
    agent_reviews: dict[str, dict[str, Any]] = Field(default_factory=dict)
    agent_status: dict[str, dict[str, Any]] = Field(default_factory=dict)
    assertions: dict[str, Check] = Field(default_factory=dict)
    messages: list[Message] = Field(default_factory=list)
    cleanup_records: list[int] = Field(default_factory=list)
    budgets: dict[str, int] = Field(default_factory=lambda: {"actions": 0, "model_tokens": 0})
    stop_reason: str = ""
    execution_status: ExecutionStatus = ExecutionStatus.RUNNING
    issues: list[RunIssue] = Field(default_factory=list)
    stopping_issue: RunIssue | None = None

    def add_issue(self, issue: RunIssue, *, terminal=False):
        self.issues.append(issue)
        if terminal:
            self.stopping_issue = issue

    def register_plan(self, plan: TestPlan):
        if self.assertion_specs:
            raise ValueError("A plan is already registered for this run")
        self.plan = plan
        self.assertion_specs = {spec.rule_id: spec for spec in plan.assertions}
        self.target_rules = list(self.assertion_specs)
        self.goals = self.target_rules.copy()
        self.rules = {spec.rule_id: (spec.workflow_id, spec.expected) for spec in plan.assertions}

    def assertion_spec(self, rule_id: str) -> AssertionSpec:
        return self.assertion_specs[rule_id]

    def unmet_dependencies(self, rule_id: str) -> list[str]:
        return [dep for dep in self.assertion_spec(rule_id).depends_on
                if dep not in self.assertions or self.assertions[dep].outcome != Outcome.PASS]

    def record_assertion(self, rule_id, passed, expected, actual, evidence_refs, action_id):
        spec = self.assertion_spec(rule_id)
        if not spec.required_capabilities.issubset(self.capabilities):
            raise ValueError(f"Unavailable capabilities for assertion {rule_id}")
        if self.unmet_dependencies(rule_id):
            raise ValueError(f"Unsatisfied dependencies for assertion {rule_id}")
        check = Check(rule_id=rule_id, workflow_id=spec.workflow_id, outcome=Outcome.PASS if passed else Outcome.FAIL,
                      expected=expected, actual=actual, evidence_refs=evidence_refs, action_id=action_id)
        # Preserve the first observed failure even if a later attempt passes.
        prior = self.assertions.get(rule_id)
        if prior is None or prior.outcome != Outcome.FAIL:
            self.assertions[rule_id] = check
        if not passed and rule_id not in self.failures:
            self.failures.append(rule_id)
            self.add_issue(RunIssue(category=IssueCategory.APPLICATION_MISMATCH, stage="assertion",
                                   code="assertion_mismatch", check_id=rule_id, evidence_refs=evidence_refs))
        if rule_id not in self.coverage:
            self.coverage.append(rule_id)
        self.pending_checks = [item for item in self.pending_checks if item != rule_id]
        return check
