"""Deterministic checks and ownership-verified cleanup for reviewed test targets."""
import hashlib
import os
import re
import time
from urllib.parse import urlsplit

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from playwright.sync_api import Error as BrowserError

from .api_contract import (ApiEvidenceUnavailable, HttpObservation, documented_response, project_shape,
                           response_violation)
from .contracts import (AssertionSpec, Capability, Contract, FollowupSelectionBasis, IssueCategory, RunIssue,
                        SpecialistDecisionTrace, TestPlan)
from .deep_contracts import ApiCheck, CheckId, DatabaseCheck
from .evaluators import EvidenceUnavailable, matches, save_evidence, value_at
from .runner import BudgetExpired
from .schemas import Check, Outcome
from .source_verification import SourceVerifier

RESOURCE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def action_budget_used(board):
    return sum(board.budgets.get(name, 0) for name in ("actions", "api_requests", "database_reads"))


class ApiEvidenceChoice(Contract):
    read_id: CheckId
    selection_basis: FollowupSelectionBasis


class DiagnosisChoice(Contract):
    check_id: CheckId
    selection_basis: FollowupSelectionBasis


def authentication_prerequisites(workflow, plan, profile):
    """Find reviewed login dependencies in the exact session of each API check."""
    dependencies = {spec.rule_id: spec.depends_on for spec in plan.assertions}
    result = {}
    for check in profile.checks:
        if not isinstance(check, ApiCheck):
            continue
        session = check.session or profile.api_session
        if not session:
            continue
        pending = list(check.depends_on)
        reached = set()
        while pending:
            key = pending.pop()
            if key not in reached:
                reached.add(key)
                pending.extend(dependencies[key])
        result[check.id] = [step.id for step in workflow.steps
                           if step.id in reached and step.session == session and step.needs_login]
    return result


def extend_plan(plan, profile):
    checkpoints = {spec.rule_id: [] for spec in plan.assertions}
    deferred = []
    for check in profile.checks:
        if check.after_browser_step is not None and check.after_browser_step not in checkpoints:
            raise ValueError("Verification checkpoint must name a reviewed browser step")
        expected = check.status if isinstance(check, ApiCheck) and check.status_only else check.expected
        spec = AssertionSpec(rule_id=check.id, workflow_id=check.layer, expected=expected,
                             depends_on=check.depends_on, required_capabilities={Capability(check.layer)})
        if check.after_browser_step is None:
            deferred.append(spec)
        else:
            checkpoints[check.after_browser_step].append(spec)
    assertions = [spec for browser_step in plan.assertions
                  for spec in (browser_step, *checkpoints[browser_step.rule_id])] + deferred
    result = TestPlan(objective=plan.objective, assertions=assertions)
    if profile.source and not profile.source.hints.keys() <= {spec.rule_id for spec in assertions}:
        raise ValueError("Source hints must reference configured assertions")
    return result


def compile_reviewed_plan(workflow, profile=None):
    """Validate coverage against the combined approved check catalog."""
    plan = workflow.assertion_plan()
    if profile is not None:
        plan = extend_plan(plan, profile)
        steps = {step.id: step for step in workflow.steps}
        for check in profile.checks:
            audit = check.session_audit if isinstance(check, DatabaseCheck) else None
            if audit is None:
                continue
            login, logout = steps.get(audit.login_check), steps.get(audit.logout_check)
            if (login is None or logout is None or login.session != audit.session or logout.session != audit.session
                    or not login.needs_login or logout.needs_login or "submit" not in logout.actions
                    or login.id not in logout.depends_on):
                raise ValueError("Session audit needs a reviewed login and dependent logout submission in the same session")
    verification_deps = {step.id: step.requires_verification for step in workflow.steps if step.requires_verification}
    approved_checks = {check.id for check in profile.checks} if profile else set()
    if any(set(ids) - approved_checks for ids in verification_deps.values()):
        raise ValueError("Browser verification dependencies must name approved verification checks")
    specs = [spec.model_copy(update={"depends_on": spec.depends_on + verification_deps[spec.rule_id]})
             if spec.rule_id in verification_deps else spec for spec in plan.assertions]
    return TestPlan(objective=plan.objective, assertions=specs, requirements=workflow.requirements)


def read_connections(profile):
    return tuple(os.getenv(name, "") if name else "" for name in (profile.api_token_env, profile.database_url_env))


class Support:
    def __init__(self, browser, profile, token, db_url, *, auth=None, select_evidence=None, select_checkpoint=None, select_correlation=None):
        self.browser = browser
        self.profile = profile
        self.board, self.store = browser.board, browser.store
        self.marker = self.board.run_id
        self.business_submissions = 0
        self.owned = {}
        self.client = None
        self.engine = None
        self.source = None
        self.token = token
        self.db_url = db_url
        self.auth = auth or {}
        self.select_evidence = select_evidence
        self.select_checkpoint = select_checkpoint
        self.select_correlation = select_correlation
        self.guard_reads = False
        self.processed_checks = set()
        self.last_discovered_submission_count = 0
        self.openapi = {}
        self.session_audits = {}
        self.audit_checks = [check for check in profile.checks if isinstance(check, DatabaseCheck) and check.session_audit]

    def setup(self):
        profile, board = self.profile, self.board
        if self.token or not profile.api_token_env:
            url = urlsplit(str(self.browser.target.url))
            headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
            self.client = httpx.Client(base_url=f"{url.scheme}://{url.netloc}", headers=headers,
                                       follow_redirects=False, trust_env=False, timeout=4)
            board.capabilities.add(Capability.API)
            if profile.source:
                self.source = SourceVerifier(profile.source, self.get_json)
        if self.db_url:
            try:
                url = make_url(self.db_url)
                if url.get_backend_name() == "postgresql":
                    self.engine = create_engine(url, connect_args={"connect_timeout": 4})
                    with self.engine.connect() as connection:
                        self.readonly(connection)
                    board.capabilities.add(Capability.DATABASE)
            except (SQLAlchemyError, EvidenceUnavailable, ValueError):
                # A configured but unavailable verifier blocks DB checks only.
                pass

    @staticmethod
    def readonly(connection):
        connection.execute(text("SET TRANSACTION READ ONLY"))
        connection.execute(text("SET LOCAL statement_timeout = '3000ms'"))
        if connection.execute(text("SHOW default_transaction_read_only")).scalar_one() != "on":
            raise EvidenceUnavailable("Verifier must default to read-only transactions")

    def get_json(self, path, **kwargs):
        status, value, _ = self.read_http(path, **kwargs)
        return status, value

    def session_headers(self, path, session=None):
        name = session or self.profile.api_session
        if not name:
            return {}
        try:
            url = str(self.client.base_url.join(path))
            cookies = self.browser.sessions[name].context.cookies([url])
        except (BrowserError, KeyError) as exc:
            raise EvidenceUnavailable("Reviewed browser session is unavailable") from exc
        # Use cookies only for this validated same-origin request. Never persist them.
        sensitive = tuple(cookie["value"] for cookie in cookies if len(cookie["value"]) >= 16)
        self.store.secret_values = tuple(dict.fromkeys((*self.store.secret_values, *sensitive)))
        value = "; ".join(f'{cookie["name"]}={cookie["value"]}' for cookie in cookies)
        return {"Cookie": value}

    def guard_request(self):
        self.browser.check_stop()
        if action_budget_used(self.board) >= self.browser.config.max_actions:
            raise BudgetExpired("Run action budget exhausted before verification read", code="action_budget_exhausted")

    def fetch(self, path, *, session=None, read_body=True, **kwargs):
        if self.client is None:
            raise EvidenceUnavailable("API capability unavailable")
        try:
            if self.guard_reads:
                self.guard_request()
            headers = self.session_headers(path, session)
            if self.guard_reads:
                self.guard_request()
                kwargs["timeout"] = max(0.001, min(4, self.browser.deadline - time.monotonic()))
                budgets = self.board.budgets
                budgets["api_requests"] = budgets.get("api_requests", 0) + 1
            with self.client.stream("GET", path, headers=headers, **kwargs) as response:
                raw = bytearray() if read_body else None
                if read_body:
                    for part in response.iter_bytes():
                        if self.guard_reads:
                            self.browser.check_stop()
                        raw.extend(part)
                        if len(raw) > 262144:
                            raise ApiEvidenceUnavailable("response_size_limit")
                if self.guard_reads:
                    self.browser.check_stop()
                return HttpObservation.from_bytes(response.status_code, response.headers.get("content-type", ""),
                                                  raw, response.headers.get("etag"))
        except httpx.HTTPError:
            if self.guard_reads:
                self.browser.check_stop()
            raise
        finally:
            self.client.cookies.clear()

    def read_http(self, path, **kwargs):
        response = self.fetch(path, **kwargs)
        return response.status, response.body, response.etag

    def api_block(self, check):
        session = check.session or self.profile.api_session
        if session is None:
            return None
        prerequisites = self.auth.get(check.id, [])
        if not prerequisites or any(
            key not in self.board.assertions or self.board.assertions[key].outcome != Outcome.PASS
            for key in prerequisites
        ):
            return {"code": "authentication_prerequisite_not_passed", "session": session,
                    "authentication_checks": prerequisites}
        if session not in self.browser.sessions:
            return {"code": "named_session_unavailable", "session": session}
        return None

    def schema_document(self, session):
        if session not in self.openapi:
            response = self.fetch(self.profile.openapi_path, session=session)
            if response.status != 200 or response.body_state != "json" or not isinstance(response.body, dict):
                raise ApiEvidenceUnavailable("openapi_document_unavailable", document_response=response.metadata())
            self.openapi[session] = response.body
        return self.openapi[session]

    def observe_api(self, check):
        path = check.path.replace("{id}", str(self.entity_key())) if check.item else check.path
        documented = None
        if self.profile.openapi_path:
            document = self.schema_document(check.session or self.profile.api_session)
            if check.response_contract is not None:
                documented = documented_response(document, check)
            elif not isinstance(value_at(document, ["paths", check.path, "get"]), dict):
                raise ApiEvidenceUnavailable("undocumented_get")
        response = self.fetch(path, session=check.session,
                              read_body=check.response_contract is not None or not check.status_only)
        actual = response.metadata()
        expected = {"status": check.status}
        if not check.status_only:
            expected["value"] = check.expected
        if documented is not None:
            actual["documented"] = documented
            schema = documented["schema"]
            if (schema is not None and response.status == check.status and response.body_state == "json"
                    and response.media_type == check.response_contract.media_type):
                actual["shape"] = project_shape(response.body, schema)
        violation = response_violation(check, actual)
        if violation:
            if documented is None:
                return False, {"status": response.status}, expected
            actual["violation"] = violation
            return False, actual, expected
        if check.status_only:
            return True, actual if documented is not None else {"status": response.status}, expected
        if response.body_state != "json":
            raise ApiEvidenceUnavailable(response.body_state, response=actual)
        try:
            value = value_at(response.body, check.field)
        except EvidenceUnavailable as exc:
            if documented is None:
                raise ApiEvidenceUnavailable("configured_field_missing", response=actual, field=check.field) from exc
            actual["value_state"] = "missing"
            actual["violation"] = {"code": "configured_field_missing", "path": check.field}
            return False, actual, expected
        actual = {**actual, "value": value} if documented is not None else {"status": response.status, "value": value}
        return matches(check.expected, value, check.match), actual, expected

    def note_post(self, url):
        policy = self.profile.resources
        if policy and urlsplit(url).path == policy.submit_path:
            self.business_submissions += 1
            self.save_tracking()
            return policy.marker_in_header
        return False

    def save_tracking(self):
        self.store.write("resource_tracking.json", {"run_id": self.marker,
                         "authorized_business_attempts": self.business_submissions,
                         "owned_ids": list(self.owned)})

    def discover(self):
        policy = self.profile.resources
        if not policy or not self.business_submissions:
            return
        status, body = self.get_json(policy.lookup_path, params={policy.lookup_parameter: self.marker})
        if status != 200:
            raise EvidenceUnavailable("Resource lookup failed")
        items = value_at(body, policy.items)
        if not isinstance(items, list) or len(items) > 20:
            raise EvidenceUnavailable("Resource lookup response is not a bounded list")
        for row in items:
            if not isinstance(row, dict) or row.get(policy.owner_field) != self.marker:
                continue
            key = row.get(policy.id_field)
            if type(key) not in (str, int) or not RESOURCE_ID.fullmatch(str(key)):
                raise EvidenceUnavailable("Run-owned resource has an invalid identifier")
            self.owned[str(key)] = key
        self.board.run_owned_ids = list(self.owned)
        self.save_tracking()

    def entity_key(self):
        if len(self.owned) != 1:
            raise EvidenceUnavailable("Exactly one verified run-owned entity is required")
        return next(iter(self.owned.values()))

    def observe(self, check):
        if isinstance(check, ApiCheck):
            return self.observe_api(check)
        if check.session_audit:
            evidence = self.session_audits.get(check.id, {})
            if "after" not in evidence:
                raise ApiEvidenceUnavailable(evidence.get("code", "session_audit_incomplete"), audit=evidence)
            return evidence["after"] == check.expected, evidence, check.expected
        key = self.marker if check.run_marker else check.key if check.key is not None else self.entity_key()
        if check.run_marker and not self.business_submissions:
            raise EvidenceUnavailable("Run-marker verification requires an observed business submission")
        rows = self.database_rows(check, key)
        if check.row_count:
            actual = self.cardinality(rows)
            return actual == check.expected, actual, check.expected
        if len(rows) != 1:
            raise EvidenceUnavailable("Database selector did not identify exactly one row")
        value = rows[0][0]
        if not isinstance(value, (str, int, float, bool, list, dict, type(None))):
            value = str(value)
        return matches(check.expected, value, check.match), value, check.expected

    @staticmethod
    def cardinality(rows):
        return ("zero", "one", "multiple")[len(rows)]

    def database_rows(self, check, key):
        self.guard_request()
        budgets = self.board.budgets
        budgets["database_reads"] = budgets.get("database_reads", 0) + 1
        # Identifiers are validated at profile loading. Values are always bound.
        projection = "1" if check.row_count else f'"{check.column}"'
        statement = text(f'SELECT {projection} FROM "{check.schema_name}"."{check.table}" '
                         f'WHERE "{check.key_column}" = :key LIMIT 2')
        with self.engine.connect() as connection:
            self.readonly(connection)
            remaining_ms = max(1, int(min(3000, (self.browser.deadline - time.monotonic()) * 1000)))
            self.browser.check_stop()
            connection.execute(text("SELECT set_config('statement_timeout', :timeout, true)"),
                               {"timeout": f"{remaining_ms}ms"})
            rows = connection.execute(statement, {"key": key}).fetchall()
        self.browser.check_stop()
        return rows

    def audit_cookie(self, audit):
        url = str(self.browser.target.url)
        parsed = urlsplit(url)
        cookies = self.browser.sessions[audit.session].context.cookies(
            [f"{parsed.scheme}://{parsed.netloc}{audit.cookie_path}"])
        return [cookie["value"] for cookie in cookies if cookie["name"] == audit.cookie_name]

    def begin_session_audits(self, step):
        keys = {}
        for check in self.audit_checks:
            audit = check.session_audit
            if audit.logout_check != step.id or Capability.DATABASE not in self.board.capabilities:
                continue
            evidence = {"session": audit.session, "method": "read_only_session_store"}
            self.session_audits[check.id] = evidence
            try:
                values = self.audit_cookie(audit)
                if len(values) != 1 or not values[0]:
                    evidence["code"] = "unique_pre_logout_cookie_unavailable"
                    continue
                # Compute the deployed store's lookup key. Never make an authenticated
                # request with the prior cookie or add either value to evidence.
                key = hashlib.sha256(values[0].encode()).hexdigest()
                evidence["before"] = self.cardinality(self.database_rows(check, key))
                if evidence["before"] == "one":
                    keys[check.id] = key
                else:
                    evidence["code"] = "pre_logout_row_not_unique"
            except (BrowserError, KeyError, SQLAlchemyError, EvidenceUnavailable):
                evidence["code"] = "pre_logout_audit_unavailable"
        return keys

    def finish_session_audits(self, step, keys):
        for check in self.audit_checks:
            if check.id not in keys:
                continue
            evidence = self.session_audits[check.id]
            if step.id not in self.board.assertions or self.board.assertions[step.id].outcome != Outcome.PASS:
                evidence["code"] = "logout_check_not_passed"
                continue
            try:
                evidence["browser_credential_removed"] = not self.audit_cookie(check.session_audit)
                evidence["after"] = self.cardinality(self.database_rows(check, keys[check.id]))
            except (BrowserError, KeyError, SQLAlchemyError, EvidenceUnavailable):
                evidence["code"] = "post_logout_audit_unavailable"

    def server_session_audit_status(self):
        if not self.audit_checks:
            return None
        outcomes = [self.board.assertions[check.id].outcome if check.id in self.board.assertions else None
                    for check in self.audit_checks]
        if Outcome.FAIL in outcomes:
            return "SESSION_STORE_ROW_RETAINED"
        if all(outcome == Outcome.PASS for outcome in outcomes):
            return "SESSION_STORE_ROW_REMOVED"
        return "NOT_VERIFIED"

    def checkpoint(self, step):
        checks = [check for check in self.profile.checks if check.after_browser_step == step.id]
        if not checks:
            return
        self.guard_reads = True
        try:
            self.resolve_resources()
            options = [check for check in checks if isinstance(check, ApiCheck)
                       and not self.board.unmet_dependencies(check.id) and not self.api_block(check)]
            if self.client is not None and self.profile.prioritize_checkpoint_api and self.select_checkpoint and len(options) > 1:
                trigger = self.board.assertions.get(step.id)
                selected = self.choose_order("api_explorer", step.id, options, trigger, self.select_checkpoint)
                if selected is not None:
                    first_api = checks.index(options[0])
                    chosen = next(check for check in options if check.id == selected)
                    checks.remove(chosen)
                    checks.insert(first_api, chosen)
            for check in checks:
                self.browser.check_stop()
                self.processed_checks.add(check.id)
                self.execute_check(check)
            self.optional_reads({check.id for check in checks})
        finally:
            self.guard_reads = False

    def choose_order(self, role, rule, options, trigger, select):
        ids = [option.id for option in options]
        context = [{"check_id": option.id, "path": option.path, "field": option.field,
                    "expected_status": option.status} for option in options]
        try:
            selected, call_id, rationale = select(self.browser, rule, context)
        except BudgetExpired as exc:
            if exc.code != "model_budget_exhausted":
                raise
            return None
        selected_id = selected if selected in ids else None
        self.store.record_decision(SpecialistDecisionTrace(
            role=role, check_id=rule, action_id="prioritize_checkpoint", source="model",
            allowed_operations=ids, requested_operation=selected, selected_operation=selected_id,
            provider_call_id=call_id, model_rationale=rationale, evidence_refs=trigger.evidence_refs if trigger else []))
        return selected_id

    def correlate_failures(self):
        for mapping in self.board.plan.requirements or ():
            checks = [self.board.assertions.get(rule) for rule in mapping.check_ids]
            failed = [check for check in checks if check and check.outcome == Outcome.FAIL and check.evidence_refs]
            for check in failed:
                related = [other for other in checks if other and other.workflow_id != check.workflow_id
                           and other.outcome in {Outcome.PASS, Outcome.FAIL} and other.evidence_refs]
                if not related:
                    continue
                self.browser.check_stop()
                ids = [item.rule_id for item in related]
                selected = None
                if len(related) > 1 and self.select_correlation is not None:
                    try:
                        selected, call_id, rationale = self.select_correlation(self.browser, check.rule_id, [
                            {"check_id": item.rule_id, "layer": item.workflow_id, "outcome": item.outcome.value}
                            for item in related])
                    except BudgetExpired as exc:
                        if exc.code != "model_budget_exhausted":
                            raise
                    else:
                        selected_refs = next((item.evidence_refs for item in related if item.rule_id == selected), [])
                        self.store.record_decision(SpecialistDecisionTrace(
                            role="diagnosis", check_id=check.rule_id, action_id="prioritize_correlation", source="model",
                            allowed_operations=ids, requested_operation=selected,
                            selected_operation=selected if selected in ids else None, provider_call_id=call_id,
                            model_rationale=rationale, evidence_refs=list(dict.fromkeys(check.evidence_refs + selected_refs))))
                related.sort(key=lambda item: item.rule_id != selected)
                refs = list(dict.fromkeys([*check.evidence_refs, *(ref for item in related for ref in item.evidence_refs)]))
                cross_layer = {"requirement": mapping.id, "check": check.rule_id, "outcome": check.outcome.value,
                               "related": [{"check": item.rule_id, "layer": item.workflow_id,
                                            "outcome": item.outcome.value} for item in related],
                               "evidence_refs": refs}
                ref = save_evidence(self.board, self.store, "source_evidence",
                                    f"correlate_{mapping.id}_{check.rule_id}", cross_layer)
                diagnosis = self.board.diagnoses.setdefault(check.rule_id, {})
                diagnosis.setdefault("cross_layer", []).append(cross_layer)
                diagnosis.setdefault("evidence_refs", []).append(ref)
                self.store.record_decision(SpecialistDecisionTrace(
                    role="diagnosis", check_id=check.rule_id, action_id="compare_layers", source="deterministic",
                    allowed_operations=["compare_layers"], selected_operation="compare_layers", evidence_refs=[ref, *refs]))

    def resolve_resources(self):
        if self.business_submissions == self.last_discovered_submission_count:
            return
        try:
            self.discover()
            self.last_discovered_submission_count = self.business_submissions
        except (httpx.HTTPError, EvidenceUnavailable) as exc:
            if not any(record.action_id == "resource_lookup" for record in self.board.evidence):
                save_evidence(self.board, self.store, "api_evidence", "resource_lookup",
                              {"outcome": "UNRESOLVED", "error_type": type(exc).__name__})

    def checks_and_diagnosis(self, browser_replay, *, browser_replayable=None, select_replay=None):
        self.guard_reads = True
        try:
            self._checks_and_diagnosis(browser_replay, browser_replayable, select_replay)
        finally:
            self.guard_reads = False

    def _checks_and_diagnosis(self, browser_replay, browser_replayable, select_replay):
        if browser_replay is not None:
            self.resolve_resources()
        check_by_id = {check.id: check for check in self.profile.checks}
        for check in self.profile.checks:
            self.browser.check_stop()
            if check.after_browser_step is None and (browser_replay is not None or isinstance(check, ApiCheck)):
                self.execute_check(check)
        if browser_replay is not None:
            self.optional_reads({check.id for check in self.profile.checks if check.id not in self.processed_checks
                                 and check.after_browser_step is None})
            self.correlate_failures()
        if browser_replay is None or not self.profile.replay_failures:
            return
        rules = tuple(self.board.failures)
        self.collect_reviewed_sources(rules)
        if self.profile.prioritize_replay and browser_replayable is not None:
            eligible = [rule for rule in rules if not (
                self.repeat_block(check_by_id[rule]) if rule in check_by_id else browser_replayable(rule))]
            if action_budget_used(self.board) >= self.browser.config.max_actions:
                eligible = []
            rules = self.prioritize_diagnosis(eligible[:12], select_replay)
        for rule in rules[:3]:
            check = check_by_id.get(rule)
            for _ in range(self.profile.replay_attempts):
                self.browser.check_stop()
                if action_budget_used(self.board) >= self.browser.config.max_actions:
                    return
                attempt = self.repeat_check(check) if check else browser_replay(rule)
                self.diagnose(rule, attempt)
                if attempt["outcome"] == "INCONCLUSIVE":
                    break

    def collect_reviewed_sources(self, rules):
        """Look up approved source hints for all failures, independently of replay."""
        if self.source is None:
            return
        hinted = [rule for rule in rules if rule in self.source.profile.hints]
        if not hinted or action_budget_used(self.board) >= self.browser.config.max_actions:
            return
        try:
            binding = self.source.verify()
        except (OSError, ValueError, httpx.HTTPError):
            return
        for rule in hinted:
            self.browser.check_stop()
            try:
                source, ref = self.source.inspect(rule, self.board, self.store, binding=binding)
            except (OSError, ValueError):
                continue
            self.board.capabilities.add(Capability.SOURCE)
            self.board.source_verified = True
            self.board.app_version = source["version"]
            diagnosis = self.board.diagnoses.setdefault(rule, {})
            diagnosis.update(source=source, root_cause_status="LIKELY",
                             explanation="This reviewed source hint matches the deployed version.",
                             uncertainty="Replay has not confirmed this mismatch. The source cause remains unconfirmed.",
                             alternative_explanations=[
                                 "Runtime data or configuration could produce the same observation.",
                                 "Another code path could produce the same observation.",
                             ])
            diagnosis.setdefault("evidence_refs", []).append(ref)

    def prioritize_diagnosis(self, candidates, select_replay):
        if not candidates:
            return candidates
        requested = call_id = rationale = None
        selected = candidates[0]
        if len(candidates) > 1 and select_replay is not None:
            self.browser.check_stop()
            options = [{"check_id": rule, "layer": self.board.assertions[rule].workflow_id,
                        "reviewed_source_hint": bool(self.profile.source and rule in self.profile.source.hints)}
                       for rule in candidates]
            try:
                requested, call_id, rationale = select_replay(self.browser, options)
            except BudgetExpired as exc:
                if exc.code != "model_budget_exhausted":
                    raise
            if requested in candidates:
                selected = requested
            self.store.record_decision(SpecialistDecisionTrace(
                role="diagnosis", check_id=selected, action_id="prioritize_replay", source="model",
                allowed_operations=candidates, requested_operation=requested,
                selected_operation=requested if requested in candidates else None,
                provider_call_id=call_id, model_rationale=rationale,
                evidence_refs=self.board.assertions[requested].evidence_refs if requested in candidates else []))
        if requested not in candidates:
            self.store.record_decision(SpecialistDecisionTrace(
                role="diagnosis", check_id=selected, action_id="order_replay", source="deterministic",
                allowed_operations=candidates, selected_operation=selected,
                evidence_refs=self.board.assertions[selected].evidence_refs))
        return [selected, *(rule for rule in candidates if rule != selected)]

    def log_check(self, check, result, ref, *, ok):
        role = "api_explorer" if isinstance(check, ApiCheck) else "auth_db_explorer"
        operation = f"verify_{check.layer}"
        action_id = f"deep_{check.id}"
        self.store.record_decision(SpecialistDecisionTrace(
            role=role, check_id=check.id, action_id=action_id, source="deterministic",
            allowed_operations=[operation], selected_operation=operation, evidence_refs=[ref]))
        event = {"proposal": {"agent": role, "goal_id": check.id, "tool": operation,
                              "arguments": {"rule_id": check.id}},
                 "result": {"action_id": action_id, "ok": ok, "evidence_refs": [ref],
                            "observation": {"outcome": result.value}},
                 "tool_call_id": None}
        self.browser.record_tool_event(event)

    def execute_check(self, check):
        board = self.board
        if isinstance(check, ApiCheck) and (blocked := self.api_block(check)):
            action_id = f"deep_{check.id}"
            ref = save_evidence(board, self.store, "api_evidence", action_id, {"blocked": blocked})
            board.assertions[check.id] = Check(rule_id=check.id, workflow_id=check.layer,
                outcome=Outcome.BLOCKED, expected=check.expected, actual=blocked,
                action_id=action_id, evidence_refs=[ref])
            board.add_issue(RunIssue(category=IssueCategory.INSUFFICIENT_EVIDENCE, stage="api",
                                     code=blocked["code"], check_id=check.id, evidence_refs=[ref]))
            return
        if board.unmet_dependencies(check.id):
            return
        if Capability(check.layer) not in board.capabilities:
            board.assertions[check.id] = Check(rule_id=check.id, workflow_id=check.layer,
                outcome=Outcome.BLOCKED, expected=check.expected, actual={"reason": "Capability unavailable"})
            board.add_issue(RunIssue(category=IssueCategory.CONFIGURATION_ENVIRONMENT, stage=check.layer,
                                     code="capability_unavailable", check_id=check.id))
            return
        action_id = f"deep_{check.id}"
        category = "api_evidence" if isinstance(check, ApiCheck) else "db_evidence"
        try:
            passed, actual, expected = self.observe(check)
        except (EvidenceUnavailable, httpx.HTTPError, SQLAlchemyError) as exc:
            details = self.unavailable(exc)
            ref = save_evidence(board, self.store, category, action_id, details)
            board.assertions[check.id] = Check(rule_id=check.id, workflow_id=check.layer,
                outcome=Outcome.INCONCLUSIVE, expected=board.assertion_spec(check.id).expected, actual=details,
                action_id=action_id, evidence_refs=[ref])
            reason_code = details.get("code", "required_evidence_unavailable")
            category_issue = IssueCategory.CONFIGURATION_ENVIRONMENT if reason_code in {
                "transport_timeout", "transport_failure", "openapi_document_unavailable"} or isinstance(
                    exc, SQLAlchemyError) else IssueCategory.INSUFFICIENT_EVIDENCE
            board.add_issue(RunIssue(category=category_issue, stage=check.layer, code=reason_code,
                                     check_id=check.id, evidence_refs=[ref]))
            self.log_check(check, Outcome.INCONCLUSIVE, ref, ok=False)
            return
        evidence = {"expected": expected, "observed": actual, "match": check.match}
        if ((isinstance(check, ApiCheck) and check.item)
                or (isinstance(check, DatabaseCheck) and check.key is None and not check.run_marker and not check.session_audit)):
            evidence["run_owned_id"] = str(self.entity_key())
        if isinstance(check, ApiCheck):
            evidence.update(method="GET", path=check.path)
            session = check.session or self.profile.api_session
            if session:
                evidence["browser_session"] = session
        ref = save_evidence(board, self.store, category, action_id, evidence)
        result = board.record_assertion(check.id, passed, expected, actual, [ref], action_id)
        self.log_check(check, result.outcome, ref, ok=True)

    @staticmethod
    def unavailable(exc):
        if isinstance(exc, ApiEvidenceUnavailable):
            return {"reason": str(exc), **exc.details}
        if isinstance(exc, httpx.HTTPError):
            code = "transport_timeout" if isinstance(exc, httpx.TimeoutException) else "transport_failure"
            return {"reason": code, "code": code, "error_type": type(exc).__name__}
        return {"reason": str(exc) if isinstance(exc, EvidenceUnavailable) else type(exc).__name__}

    def optional_reads(self, triggers=None):
        for trigger in dict.fromkeys(read.after_check for read in self.profile.optional_api_reads):
            if triggers is not None and trigger not in triggers:
                continue
            check = self.board.assertions.get(trigger)
            if check is None or check.outcome not in {Outcome.FAIL, Outcome.INCONCLUSIVE}:
                continue
            config = next(item for item in self.profile.checks if item.id == trigger)
            candidates = [read for read in self.profile.optional_api_reads if read.after_check == trigger]
            ids = [read.id for read in candidates]
            action_id = f"optional_{trigger}"
            selected = requested = call_id = rationale = None
            source = "deterministic"
            details = {}
            refs = list(check.evidence_refs)
            try:
                self.guard_request()
                if len(ids) == 1:
                    selected = ids[0]
                elif self.select_evidence is not None:
                    source = "model"
                    actual = check.actual if isinstance(check.actual, dict) else {}
                    code = actual.get("code") or actual.get("violation", {}).get("code")
                    if code is None:
                        code = "unexpected_status" if actual.get("status") != config.status else "value_mismatch"
                    requested, call_id, rationale = self.select_evidence(self.browser, trigger, code, candidates)
                    if requested in ids:
                        selected = requested
                if selected is not None:
                    option = next(read for read in candidates if read.id == selected)
                    response = self.fetch(option.path, session=config.session, read_body=False)
                    details = {"method": "GET", "path": option.path, "observed": response.metadata()}
                else:
                    details = {"reason": "no_approved_selection"}
            except BudgetExpired as exc:
                if exc.code != "model_budget_exhausted":
                    raise
                details = {"reason": exc.code}
            except (EvidenceUnavailable, httpx.HTTPError) as exc:
                details = self.unavailable(exc)
            finally:
                if details:
                    refs.append(save_evidence(self.board, self.store, "api_evidence", action_id, details))
                self.store.record_decision(SpecialistDecisionTrace(
                    role="api_explorer", check_id=trigger, action_id=action_id, source=source,
                    allowed_operations=ids, requested_operation=requested, selected_operation=selected,
                    provider_call_id=call_id, model_rationale=rationale, evidence_refs=refs))

    def repeat_block(self, check):
        if isinstance(check, DatabaseCheck) and check.session_audit:
            return "A session-store snapshot requires a fresh authorized logout workflow"
        if isinstance(check, ApiCheck) and (check.session or self.profile.api_session):
            return "This check requires its authenticated browser session"
        return None

    def repeat_check(self, check):
        reason = self.repeat_block(check)
        if reason:
            return {"outcome": "INCONCLUSIVE", "starting_state": "Fresh read required", "steps": [],
                    "reason": reason}
        try:
            if isinstance(check, ApiCheck):
                self.client.cookies.clear()
            passed, actual, _ = self.observe(check)
            original = self.board.assertions[check.id].actual
            outcome = "REPRODUCED" if not passed and matches(original, actual, "equals") else "NOT_REPRODUCED"
            return {"outcome": outcome, "actual": actual, "starting_state": "Fresh read without browser session",
                    "steps": [f"Repeat configured {check.layer} read"]}
        except (EvidenceUnavailable, httpx.HTTPError, SQLAlchemyError) as exc:
            return {"outcome": "INCONCLUSIVE", "starting_state": "Fresh read without browser session",
                    "steps": [], "reason": type(exc).__name__}

    def diagnose(self, rule, attempt):
        prior = self.board.diagnoses.get(rule, {})
        previous = prior.get("replay", [])
        attempt = {**attempt, "attempt": len(previous) + 1, "reproduced": attempt["outcome"] == "REPRODUCED"}
        suffix = f"_{attempt['attempt']}" if previous else ""
        ref = save_evidence(self.board, self.store, "source_evidence", f"replay_{rule}{suffix}", attempt)
        attempts = [*previous, attempt]
        outcomes = {item["outcome"] for item in attempts}
        inconsistent = {"REPRODUCED", "NOT_REPRODUCED"} <= outcomes
        confirmed = "REPRODUCED" in outcomes and not inconsistent
        diagnosis = {"behavioral_status": "INCONSISTENT" if inconsistent else "CONFIRMED" if confirmed else "OBSERVED",
                     "replay": attempts, "reproduction_attempts": len(attempts),
                     "evidence_refs": [ref, *([attempt["observation_ref"]] if attempt.get("observation_ref") else [])]}
        if inconsistent:
            diagnosis.update(explanation="Fresh replay attempts produced different results.",
                             uncertainty="The original mismatch was observed. The cause remains unconfirmed.")
        elif confirmed and prior.get("source"):
            diagnosis.update(explanation="The reproduced mismatch aligns with the reviewed source hint.",
                             uncertainty="This is a likely source location. Causation remains unconfirmed.")
        diagnosis["evidence_refs"] = list(dict.fromkeys([*prior.get("evidence_refs", []), *diagnosis["evidence_refs"]]))
        self.board.diagnoses[rule] = {**prior, **diagnosis}
        self.store.record_decision(SpecialistDecisionTrace(
            role="diagnosis", check_id=rule, action_id=f"replay_{rule}{suffix}", source="deterministic",
            allowed_operations=["verify_reproduction"], selected_operation="verify_reproduction",
            evidence_refs=diagnosis["evidence_refs"]))

    def cleanup(self, result):
        try:
            return self.reconcile(result)
        finally:
            if self.engine is not None:
                self.engine.dispose()
            if self.client is not None:
                self.client.close()

    def reconcile(self, result):
        policy = self.profile.resources
        if not policy:
            return result
        details = result["application_data"]
        details["tracked_business_post_attempts"] = self.business_submissions
        if not self.business_submissions:
            # Report scope explicitly. Authentication posts do not establish ownership.
            details["business_records"] = "NO_TRACKED_BUSINESS_SUBMISSION"
            return result
        records = []
        try:
            self.discover()
            for key in self.owned:
                records.append(self.remove_owned(key) if policy.remove else {"id": key, "outcome": "RETAINED"})
        except (EvidenceUnavailable, httpx.HTTPError):
            records.append({"outcome": "UNRESOLVED"})
        if not records or any(row["outcome"] == "UNRESOLVED" for row in records):
            disposition = "UNRESOLVED"
            if policy.remove:
                result["outcome"] = "INCONCLUSIVE"
        else:
            disposition = "REMOVED" if policy.remove else "RETAINED"
        details.update(outcome=disposition, removal_verified=disposition == "REMOVED")
        result["records"] = records
        details["evidence"] = save_evidence(self.board, self.store, "api_evidence", "reconciliation",
                                            {"outcome": disposition, "records": records})
        return result

    def remove_owned(self, key):
        policy = self.profile.resources
        path = policy.item_path.replace("{id}", key)
        status, body, version = self.read_http(path)
        if (status != 200 or not isinstance(body, dict) or body.get(policy.owner_field) != self.marker
                or str(body.get(policy.id_field)) != key or not version
                or not re.fullmatch(r'"[^"\r\n]+"', version)):
            return {"id": key, "outcome": "UNRESOLVED"}
        try:
            # This configured cleanup endpoint must enforce the strong version precondition.
            with self.client.stream("DELETE", path, headers={**self.session_headers(path), "If-Match": version}) as response:
                delete_status = response.status_code
        except httpx.HTTPError:
            delete_status = None
        finally:
            self.client.cookies.clear()
        status, _, _ = self.read_http(path)
        return {"id": key, "outcome": "REMOVED" if status == 404 else "UNRESOLVED",
                "delete_status": delete_status, "after_status": status}
