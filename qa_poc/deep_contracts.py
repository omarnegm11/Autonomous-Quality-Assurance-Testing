"""Operator-reviewed configuration for functional verification."""
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, JsonValue, field_validator, model_validator

from .contracts import Contract

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z_0-9]{0,62}$")]
CheckId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,60}$")]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
ValuePath = list[str | int]


def endpoint(value: str, *, item=False) -> str:
    parsed = urlsplit(value)
    suffix = value.replace("{id}", "", 1) if item else value
    if (not value.startswith("/") or value.startswith("//") or parsed.netloc or parsed.query or parsed.fragment
            or any(c in "%\\{}" or ord(c) <= 32 for c in suffix)
            or any(part in {".", ".."} for part in value.split("/"))
            or (item and value.count("{id}") != 1)):
        raise ValueError("Provide a plain origin-relative path with only the approved item placeholder")
    return value


class CheckBase(Contract):
    id: CheckId
    expected: JsonValue
    match: Literal["equals", "contains"] = "equals"
    depends_on: list[CheckId] = Field(default_factory=list)
    after_browser_step: CheckId | None = Field(default=None, exclude_if=lambda value: value is None)


class ApiResponseContract(Contract):
    """Exact documented status with a JSON representation or no response body."""

    media_type: Annotated[str, Field(pattern=r"^application/(json|[a-z0-9._-]+\+json)$")] | None = None


class ApiCheck(CheckBase):
    layer: Literal["api"] = "api"
    path: str
    item: bool = False
    session: Identifier | None = None
    status: int = Field(default=200, ge=100, le=599)
    status_only: bool = False
    field: ValuePath = Field(default_factory=list)
    response_contract: ApiResponseContract | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_path(self):
        endpoint(self.path, item=self.item)
        if self.response_contract is not None and self.response_contract.media_type is None and not self.status_only:
            raise ValueError("An empty response contract must use a status-only check")
        return self


class ApiEvidenceRead(Contract):
    id: CheckId
    after_check: CheckId
    path: str
    purpose: str = Field(min_length=1, max_length=160)

    @field_validator("path")
    @classmethod
    def validate_path(cls, value):
        return endpoint(value)


class SessionStoreAudit(Contract):
    session: Identifier
    login_check: CheckId
    logout_check: CheckId
    cookie_name: Identifier
    cookie_path: str = "/"
    storage_key: Literal["sha256"]

    @field_validator("cookie_path")
    @classmethod
    def validate_cookie_path(cls, value):
        return endpoint(value)


class DatabaseCheck(CheckBase):
    layer: Literal["database"] = "database"
    schema_name: Identifier = "public"
    table: Identifier
    key_column: Identifier
    key: str | int | None = None
    column: Identifier | None = Field(default=None, exclude_if=lambda value: value is None)
    row_count: bool = Field(default=False, exclude_if=lambda value: not value)
    run_marker: bool = Field(default=False, exclude_if=lambda value: not value)
    session_audit: SessionStoreAudit | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_selector(self):
        if self.row_count:
            if self.column is not None or self.expected not in ("zero", "one", "multiple") or self.match != "equals":
                raise ValueError("Row-count checks accept zero, one, or multiple, with no value column")
        elif self.column is None:
            raise ValueError("Value checks require a column")
        if self.run_marker and self.key is not None:
            raise ValueError("Run-marker checks must omit a literal key")
        if self.session_audit and (not self.row_count or self.expected != "zero" or self.key is not None
                                   or self.run_marker or self.session_audit.logout_check not in self.depends_on):
            raise ValueError("Session audits require a zero-row check depending on its reviewed logout")
        return self


class ResourcePolicy(Contract):
    submit_path: str
    marker_alias: Identifier = "marker"
    marker_in_header: bool = False
    lookup_path: str
    lookup_parameter: Identifier
    items: ValuePath = Field(default_factory=list)
    id_field: Identifier
    owner_field: Identifier
    item_path: str
    remove: bool = False

    @field_validator("submit_path", "lookup_path")
    @classmethod
    def validate_path(cls, value):
        return endpoint(value)

    @field_validator("marker_alias")
    @classmethod
    def separate_identity(cls, value):
        if value in {"username", "password"}:
            raise ValueError("The business marker must use a separate test data alias")
        return value

    @field_validator("item_path")
    @classmethod
    def validate_item(cls, value):
        return endpoint(value, item=True)


class SourceProfile(Contract):
    root: str
    version_path: str
    manifest_sha256: Digest
    hints: dict[CheckId, Identifier]

    @field_validator("version_path")
    @classmethod
    def validate_path(cls, value):
        return endpoint(value)


class VerificationProfile(Contract):
    checks: list[Annotated[ApiCheck | DatabaseCheck, Field(discriminator="layer")]] = Field(default_factory=list, max_length=80)
    api_token_env: Identifier | None = None
    api_session: Identifier | None = None
    database_url_env: Identifier | None = None
    openapi_path: str | None = None
    replay_failures: bool = False
    replay_attempts: int = Field(default=1, ge=1, le=3, strict=True, exclude_if=lambda value: value == 1)
    prioritize_replay: bool = Field(default=False, exclude_if=lambda value: not value)
    prioritize_checkpoint_api: bool = Field(default=False, exclude_if=lambda value: not value)
    resources: ResourcePolicy | None = None
    source: SourceProfile | None = None
    optional_api_reads: list[ApiEvidenceRead] = Field(default_factory=list, max_length=12, exclude_if=lambda value: not value)

    def api_browser_sessions(self):
        return {name for name in (self.api_session, *(check.session for check in self.checks
                if isinstance(check, ApiCheck))) if name}

    def browser_sessions(self):
        return self.api_browser_sessions() | {check.session_audit.session for check in self.checks
                                              if isinstance(check, DatabaseCheck) and check.session_audit}

    @field_validator("openapi_path")
    @classmethod
    def validate_path(cls, value):
        return endpoint(value) if value is not None else None

    @model_validator(mode="after")
    def validate_connections(self):
        api = {check.id: check for check in self.checks if isinstance(check, ApiCheck)}
        if any(check.response_contract is not None for check in api.values()) and not self.openapi_path:
            raise ValueError("A response contract requires a reviewed OpenAPI path")
        ids = [read.id for read in self.optional_api_reads]
        if len(set(ids)) != len(ids) or set(ids) & {check.id for check in self.checks}:
            raise ValueError("Optional API read IDs must be unique and separate from check IDs")
        for read in self.optional_api_reads:
            if read.after_check not in api:
                raise ValueError("Optional reads require an approved API check as their trigger")
            if read.path == api[read.after_check].path:
                raise ValueError("Optional reads must supply evidence from a different endpoint")
        for trigger in api:
            paths = [read.path for read in self.optional_api_reads if read.after_check == trigger]
            if len(paths) > 4 or len(set(paths)) != len(paths):
                raise ValueError("Use at most four distinct optional endpoints per API check")
        if self.api_token_env and self.api_browser_sessions():
            raise ValueError("Choose either browser-session API access or a verifier bearer token")
        if self.source and self.api_browser_sessions():
            raise ValueError("Source verification requires a session-independent endpoint")
        if self.source and not self.replay_failures:
            raise ValueError("Source diagnosis requires failure replay")
        if self.prioritize_replay and not self.replay_failures:
            raise ValueError("Replay prioritization requires reviewed failure replay")
        if self.replay_attempts > 1 and not self.replay_failures:
            raise ValueError("Multiple attempts require reviewed failure replay")
        for check in self.checks:
            if isinstance(check, DatabaseCheck) and not self.database_url_env:
                raise ValueError("Database checks require a dedicated verifier URL reference")
            if (isinstance(check, ApiCheck) and check.item or
                    isinstance(check, DatabaseCheck) and check.key is None and check.session_audit is None
                    ) and not self.resources:
                raise ValueError("A run-owned entity check requires resource tracking")
        return self


class SourceFile(Contract):
    path: str
    sha256: Digest
    literal: str = Field(min_length=1, max_length=120)


class SourceManifest(Contract):
    version: str = Field(min_length=1, max_length=160)
    files: dict[Identifier, SourceFile] = Field(min_length=1, max_length=20)
