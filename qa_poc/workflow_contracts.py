"""Reviewed browser workflows and the bounded action interface."""
from typing import Annotated, Literal
import re
from urllib.parse import urlsplit

from pydantic import AnyHttpUrl, Field, model_validator

from .contracts import (AssertionSpec, BrowserSelectionBasis, Capability, Contract, RequirementMapping, RuleId, TargetProfile,
                        TestObjective, TestPlan, validate_coverage)

ActionName = Literal["navigate", "click", "fill", "select", "toggle", "submit", "reload", "wait", "check"]
SemanticName = Annotated[str, Field(min_length=1, max_length=160, pattern=r"\S")]


def origin(url):
    parsed = urlsplit(str(url))
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def graphql_read_key(query):
    return tuple(re.findall(r"[_A-Za-z][_0-9A-Za-z]*|[^\s,]", query))


class BrowserGraphQLRead(Contract):
    path: str = Field(pattern=r"^/[a-zA-Z0-9_/-]+$", max_length=160)
    query: str = Field(min_length=3, max_length=2000)
    variables: dict[SemanticName, SemanticName] = Field(default_factory=dict, max_length=8,
                                                       exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def require_literal_selection(self):
        tokens = graphql_read_key(self.query)
        if (not tokens or tokens[0] not in {"{", "query"} or "{" not in tokens or tokens[-1] != "}"
                or not re.fullmatch(r"[\s{},:_A-Za-z0-9()$!]+", self.query)):
            raise ValueError("Review a single GraphQL read with explicitly bound variables")
        variables = {tokens[index + 1] for index, token in enumerate(tokens[:-1]) if token == "$"}
        if variables != self.variables.keys():
            raise ValueError("Each GraphQL variable needs an exact reviewed value")
        depth = 0
        for token in tokens[tokens.index("{"):-1]:
            depth += int(token == "{") - int(token == "}")
            if depth < 1:
                raise ValueError("Review exactly one GraphQL read")
        if depth != 1:
            raise ValueError("Review a balanced GraphQL selection")
        return self


class WorkflowRequest(Contract):
    target: TargetProfile
    objective: TestObjective
    sessions: list[str] = Field(default_factory=lambda: ["default"], min_length=1, max_length=12)
    browser_read_origins: list[AnyHttpUrl] = Field(default_factory=list, max_length=8,
                                                  exclude_if=lambda value: not value)
    browser_graphql_reads: list[BrowserGraphQLRead] = Field(default_factory=list, max_length=8,
                                                           exclude_if=lambda value: not value)
    allow_submit: bool = False
    retain_fixture_data: bool = False

    @model_validator(mode="after")
    def supported_target(self):
        if self.target.adapter != "browser":
            raise ValueError("A browser target is required")
        if len(set(self.sessions)) != len(self.sessions) or any(not name.strip() for name in self.sessions):
            raise ValueError("Session names must be nonempty and unique")
        read_origins = set()
        for url in self.browser_read_origins:
            if (url.scheme != "https" or url.path not in (None, "/") or url.username is not None
                    or url.password is not None or url.query is not None or url.fragment is not None):
                raise ValueError("Browser read dependencies must be bare HTTPS origins")
            dependency = origin(url)
            if dependency == origin(self.target.url) or dependency in read_origins:
                raise ValueError("Browser read dependencies must be distinct external origins")
            read_origins.add(dependency)
        if self.retain_fixture_data and not self.allow_submit:
            raise ValueError("Fixture retention applies to approved submissions")
        if not self.objective.expected_outcomes:
            raise ValueError("Provide reviewable expected outcomes")
        return self


class ObservationGate(Contract):
    """Reviewer-specified readiness, independent of the asserted result."""
    field: Literal["path", "status_text", "visible_text", "title"]
    match: Literal["equals", "contains", "nonempty"] = "equals"
    value: str = Field(default="", max_length=400)

    @model_validator(mode="after")
    def require_value(self):
        if self.match != "nonempty" and not self.value.strip():
            raise ValueError("A readiness comparison needs a nonempty value")
        return self


class NamedControl(Contract):
    name: SemanticName
    role: SemanticName | None = None
    form: SemanticName | None = Field(default=None, exclude_if=lambda value: value is None)


class LoadingComplete(Contract):
    kind: Literal["loading_complete"]


class ControlEnabled(NamedControl):
    kind: Literal["control_enabled"]


class ControlAbsent(NamedControl):
    kind: Literal["control_absent"]


class LocationReady(Contract):
    kind: Literal["location"]
    path: str = Field(pattern=r"^/[^?#]*$", max_length=240)
    query: dict[SemanticName, SemanticName] = Field(default_factory=dict, max_length=8)


class StableResult(Contract):
    kind: Literal["stable_result"]
    field: Literal["status_text", "visible_text", "table_rows", "url"]
    quiet_ms: int = Field(default=300, ge=100, le=2000, strict=True)
    allow_empty: bool = False


class RequiredAction(Contract):
    action: Literal["navigate", "reload", "click", "fill", "select", "toggle"]
    control: NamedControl | None = None
    data_key: str | None = None

    @model_validator(mode="after")
    def validate_action(self):
        if self.control and self.action in {"navigate", "reload"}:
            raise ValueError("Page actions cannot specify a control")
        if self.data_key and self.action not in {"fill", "select"}:
            raise ValueError("Only input actions can specify a data alias")
        return self


class ReadinessPolicy(Contract):
    conditions: list[Annotated[LoadingComplete | ControlEnabled | ControlAbsent | LocationReady | StableResult,
                               Field(discriminator="kind")]] = Field(
        min_length=1, max_length=6)
    timeout_ms: int = Field(default=4000, ge=250, le=5000, strict=True)
    after_action: Literal["navigate", "reload", "click", "fill", "select", "toggle", "submit"] | None = None
    after_control: NamedControl | None = None
    prerequisites: list[RequiredAction] = Field(default_factory=list, max_length=8,
                                                exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def check_window(self):
        if self.prerequisites and self.after_action is None:
            raise ValueError("Required actions need a final readiness trigger")
        if self.after_control and self.after_action not in {"click", "fill", "select", "toggle", "submit"}:
            raise ValueError("A readiness trigger control requires an element action")
        if any(isinstance(item, StableResult) and item.quiet_ms >= self.timeout_ms for item in self.conditions):
            raise ValueError("The quiet interval must be shorter than the readiness timeout")
        return self


class TableProjection(Contract):
    name: SemanticName | None = None
    columns: list[SemanticName] = Field(min_length=1, max_length=8)
    max_rows: int = Field(default=20, ge=1, le=30, strict=True)

    @model_validator(mode="after")
    def unique_columns(self):
        if len(set(self.columns)) != len(self.columns):
            raise ValueError("Table column names must be unique")
        return self


class WorkflowStep(Contract):
    id: str = Field(min_length=1, max_length=60, pattern=r"^[a-zA-Z0-9_-]+$")
    goal: str = Field(min_length=1, max_length=400)
    expected: Annotated[str, Field(min_length=1, max_length=400)] | list[list[str]] | list[str]
    field: Literal["title", "visible_text", "url", "status_text", "table_rows", "visible_control"] = "visible_text"
    match: Literal["contains", "equals", "contains_all", "in_order"] = "contains"
    session: str = "default"
    needs_login: bool = False
    depends_on: tuple[str, ...] = ()
    requires_verification: tuple[RuleId, ...] = Field(default=(), exclude_if=lambda value: not value)
    actions: list[ActionName] = Field(min_length=1, max_length=9)
    gate: ObservationGate | None = None
    readiness: ReadinessPolicy | None = Field(default=None, exclude_if=lambda value: value is None)
    entry_readiness: ReadinessPolicy | None = Field(default=None, exclude_if=lambda value: value is None)
    table: TableProjection | None = Field(default=None, exclude_if=lambda value: value is None)
    text_region: str | None = Field(default=None, max_length=160, pattern=r"^[.A-Za-z_][.># A-Za-z_0-9-]*$",
                                    exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def check_observation(self):
        if self.entry_readiness and self.entry_readiness.after_action:
            raise ValueError("Entry readiness cannot depend on an action in the step")
        if self.text_region and self.field != "visible_text":
            raise ValueError("A text region requires a visible-text assertion")
        if self.readiness:
            if self.gate or "wait" in self.actions:
                raise ValueError("Structured readiness replaces the legacy gate and wait action for this step")
            if self.readiness.after_action and self.readiness.after_action not in self.actions:
                raise ValueError("The readiness trigger must be an approved action")
            if any(item.action not in self.actions for item in self.readiness.prerequisites):
                raise ValueError("Required actions must be approved for the step")
            if self.readiness.after_action is None and set(self.actions) != {"check"}:
                raise ValueError("Readiness on step entry requires a check-only step or an approved action trigger")
        if self.match in {"contains_all", "in_order"}:
            if (self.field != "visible_text" or not isinstance(self.expected, list)
                    or not 1 <= len(self.expected) <= 20
                    or any(not isinstance(item, str) or not item.strip() or len(item) > 160 for item in self.expected)
                    or "wait" in self.actions):
                raise ValueError("Text fragment checks require visible text, 1–20 literal fragments and structured readiness if waiting is needed")
        elif self.field == "table_rows":
            if not self.table or self.match != "equals" or not isinstance(self.expected, list):
                raise ValueError("A table assertion needs a reviewed projection and exact expected rows")
            if len(self.expected) > self.table.max_rows or any(
                len(row) != len(self.table.columns) or any(len(cell) > 160 for cell in row) for row in self.expected
            ):
                raise ValueError("Expected rows exceed the reviewed table projection")
        elif not isinstance(self.expected, str):
            raise ValueError("A text assertion needs a string")
        if self.field == "visible_control" and self.match != "equals":
            raise ValueError("Visible control checks require the exact accessible label")
        if self.field == "visible_control" and ("wait" in self.actions or len(self.expected) > 160):
            raise ValueError("Visible control checks use bounded labels and reviewed readiness instead of wait")
        if self.readiness and not self.table and any(isinstance(item, StableResult) and item.field == "table_rows"
                                                   for item in self.readiness.conditions):
            raise ValueError("Stable table readiness requires a table projection")
        return self


class WorkflowDraft(Contract):
    steps: list[WorkflowStep] = Field(min_length=1, max_length=12)
    requirements: list[RequirementMapping] | None = None


class ReviewedWorkflow(Contract):
    request: WorkflowRequest
    steps: list[WorkflowStep] = Field(min_length=1, max_length=40)
    requirements: list[RequirementMapping] | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_steps(self):
        self.assertion_plan()
        validate_coverage(self.requirements, self.request.objective.expected_outcomes)
        for step in self.steps:
            if step.session not in self.request.sessions:
                raise ValueError(f"Unknown session for {step.id}")
            if "check" not in step.actions:
                raise ValueError(f"Step {step.id} needs a check action")
            if "submit" in step.actions and not self.request.allow_submit:
                raise ValueError("Form submission requires explicit approval")
        return self

    def assertion_plan(self):
        return TestPlan(objective=self.request.objective, assertions=[
            AssertionSpec(rule_id=step.id, workflow_id="browser", expected=step.expected,
                          depends_on=step.depends_on,
                          required_capabilities={Capability.BROWSER, Capability.AUTHENTICATION}
                          if step.needs_login else {Capability.BROWSER})
            for step in self.steps
        ])


class BrowserAction(Contract):
    action: ActionName
    ref: str = Field(default="", description="Current control reference for an element action")
    data_key: str = Field(default="", description="Approved data key for fill or select")
    checked: bool = True


class ModelBrowserAction(BrowserAction):
    selection_basis: BrowserSelectionBasis = Field(description="Public reason for the action")
