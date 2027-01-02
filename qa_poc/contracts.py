"""Data shared by planners, target adapters and evidence reporting."""
from enum import Enum
from typing import Annotated, Literal

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Capability(str, Enum):
    BROWSER = "browser"
    API = "api"
    AUTHENTICATION = "authentication"
    DATABASE = "database"
    SOURCE = "source"


class TargetProfile(Contract):
    url: AnyHttpUrl
    adapter: Literal["browser"] = "browser"

    @field_validator("url")
    @classmethod
    def reject_embedded_credentials(cls, url):
        if url.username is not None or url.password is not None:
            raise ValueError("Use a URL without embedded credentials")
        return url


class TestObjective(Contract):
    description: str = Field(min_length=1)
    expected_outcomes: list[str] = Field(default_factory=list)
    test_data: dict[str, str] = Field(default_factory=dict)


RuleId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,60}$")]
Role = Literal["ui_explorer", "api_explorer", "auth_db_explorer", "diagnosis"]


class RequirementMapping(Contract):
    id: RuleId
    outcome_index: int = Field(ge=0, strict=True)
    check_ids: list[RuleId] = Field(default_factory=list)
    unsupported_reason: str | None = Field(default=None, max_length=400)

    @model_validator(mode="after")
    def require_disposition(self):
        if self.unsupported_reason is not None and not self.unsupported_reason.strip():
            raise ValueError("An unsupported requirement needs a reason")
        if bool(self.check_ids) == bool(self.unsupported_reason):
            raise ValueError("Each requirement needs either checks or an unsupported reason")
        if len(set(self.check_ids)) != len(self.check_ids):
            raise ValueError("A requirement cannot repeat a check ID")
        return self


def validate_coverage(requirements, expected_outcomes, known_checks=None):
    if requirements is None:
        return  # The absence of a mapping is the explicit legacy state.
    if not requirements or len({item.id for item in requirements}) != len(requirements):
        raise ValueError("Coverage requires unique requirement IDs")
    indexes = [item.outcome_index for item in requirements]
    if sorted(indexes) != list(range(len(expected_outcomes))):
        raise ValueError("Map every expected outcome exactly once")
    if known_checks is not None:
        for item in requirements:
            if set(item.check_ids) - known_checks:
                raise ValueError(f"Requirement {item.id} references unknown checks")


class ExecutionStatus(str, Enum):
    RUNNING = "RUNNING"
    FINISHED = "FINISHED"
    BLOCKED = "BLOCKED"
    CANCELLED = "CANCELLED"


class CoverageOutcome(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    BLOCKED = "BLOCKED"
    INCONCLUSIVE = "INCONCLUSIVE"
    UNTESTED = "UNTESTED"
    UNMAPPED = "UNMAPPED"


class RequirementResult(Contract):
    id: RuleId
    outcome_index: int
    expected: str
    check_ids: list[RuleId]
    outcome: CoverageOutcome
    reason: str | None = None


class RequirementCoverage(Contract):
    status: Literal["mapped", "unmapped"]
    requirements: list[RequirementResult] = Field(default_factory=list)


class IssueCategory(str, Enum):
    APPLICATION_MISMATCH = "application_mismatch"
    AGENT_EXECUTION = "agent_execution"
    PROVIDER = "provider"
    CONFIGURATION_ENVIRONMENT = "configuration_environment"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    CANCELLATION = "cancellation"


class RunIssue(Contract):
    category: IssueCategory
    stage: RuleId
    code: RuleId
    check_id: str | None = None
    evidence_refs: list[str] = Field(default_factory=list)
    elapsed_ms: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    unmet_conditions: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)


class RankedAction(Contract):
    operation: RuleId
    control_ref: str = Field(default="", exclude_if=lambda value: not value)
    data_alias: str = Field(default="", exclude_if=lambda value: not value)
    score: int
    reasons: list[str]


BrowserSelectionBasis = Literal["observed_control", "required_action", "reviewed_input", "fresh_observation",
                                "wait_for_condition", "compare_observed_result", "expected_result", "observed_mismatch"]


class BrowserSelectionRationale(Contract):
    basis: BrowserSelectionBasis | None = None
    status: Literal["supported", "unsupported", "missing"]
    control_ref: str | None = Field(default=None, exclude_if=lambda value: value is None)
    observation_field: str | None = Field(default=None, exclude_if=lambda value: value is None)
    observed_comparison: Literal["match", "mismatch", "unavailable"] | None = Field(
        default=None, exclude_if=lambda value: value is None)


FollowupSelectionBasis = Literal["reviewed_read_purpose", "reviewed_checkpoint", "reproduce_mismatch",
                                 "reviewed_source_hint", "contrast_layer_outcome", "corroborate_layer_mismatch"]


class FollowupSelectionRationale(Contract):
    basis: FollowupSelectionBasis | None = None
    status: Literal["supported", "unsupported", "missing"]
    option: dict[str, JsonValue] | None = Field(default=None, exclude_if=lambda value: value is None)


class SpecialistDecisionTrace(Contract):
    role: Role
    check_id: RuleId
    action_id: str = Field(min_length=1, max_length=120)
    source: Literal["model", "fixed", "random", "scripted", "deterministic"]
    allowed_operations: list[RuleId] = Field(max_length=32)
    requested_operation: RuleId | None = None
    selected_operation: RuleId | None = None
    rejection_reason: str | None = Field(default=None, exclude_if=lambda value: value is None)
    blocked_operations: dict[RuleId, str] = Field(default_factory=dict, exclude_if=lambda value: not value)
    prerequisite_action_ids: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    ranked_actions: list[RankedAction] = Field(default_factory=list, exclude_if=lambda value: not value)
    ranked_action_count: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    model_rationale: BrowserSelectionRationale | FollowupSelectionRationale | None = Field(
        default=None, exclude_if=lambda value: value is None)
    provider_call_id: str | None = Field(default=None, max_length=160)
    evidence_refs: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def match_source_and_scope(self):
        if self.provider_call_id is not None and self.source != "model":
            raise ValueError("Only a model decision can carry a provider call ID")
        if self.selected_operation is not None and self.selected_operation not in self.allowed_operations:
            raise ValueError("A selected operation must be in the reviewed options")
        if self.rejection_reason is not None and self.selected_operation is not None:
            raise ValueError("A rejected decision cannot select an operation")
        return self


class AssertionSpec(Contract):
    rule_id: str = Field(min_length=1)
    workflow_id: str = Field(min_length=1)
    expected: JsonValue
    observation_field: Literal["status", "title", "visible_text"] | None = None
    depends_on: tuple[str, ...] = ()
    required_capabilities: frozenset[Capability] = frozenset()
    test_role: str | None = None


class TestPlan(Contract):
    objective: TestObjective
    assertions: list[AssertionSpec] = Field(min_length=1)
    requirements: list[RequirementMapping] | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def ordered_dependencies(self):
        seen = set()
        for spec in self.assertions:
            if spec.rule_id in seen:
                raise ValueError(f"Duplicate assertion ID: {spec.rule_id}")
            if len(set(spec.depends_on)) != len(spec.depends_on):
                raise ValueError(f"{spec.rule_id} repeats a dependency")
            missing = set(spec.depends_on) - seen
            if missing:
                raise ValueError(f"{spec.rule_id} requires earlier assertions: {', '.join(sorted(missing))}")
            seen.add(spec.rule_id)
        validate_coverage(self.requirements, self.objective.expected_outcomes, seen)
        return self


class PageControl(Contract):
    ref: str
    role: str
    label: str
    disabled: bool = False
    filled: bool | None = None
    checked: bool | None = None
    selected: str | None = None
    options: list[str] = Field(default_factory=list)
    input_type: str = ""
    form: str | None = Field(default=None, exclude_if=lambda value: value is None)
    external_navigation: bool = Field(default=False, exclude_if=lambda value: not value)
    link_group: int | None = Field(default=None, exclude_if=lambda value: value is None)


class PageObservation(Contract):
    url: AnyHttpUrl
    status: int
    title: str
    visible_text: str
    status_text: str = ""
    controls: list[PageControl] = Field(default_factory=list)
    document_ready: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    loading: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    text_region_state: Literal["complete", "ambiguous", "missing"] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    truncated_projections: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    table: "TableObservation | None" = Field(default=None, exclude_if=lambda value: value is None)


class TableObservation(Contract):
    state: Literal["complete", "missing", "ambiguous", "unsupported", "truncated"]
    name: str = ""
    columns: list[str] = Field(default_factory=list)
    rows: list[list[str]] = Field(default_factory=list)


class EvidenceRecord(Contract):
    action_id: str
    kind: str
    artifact: str
    captured_at: str
