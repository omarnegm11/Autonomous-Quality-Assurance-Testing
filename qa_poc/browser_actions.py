"""Semantic observation and actions for approved functional workflows."""
import json
import time
from urllib.parse import urljoin, urlsplit

import httpx

from playwright.sync_api import Error, TimeoutError

from .browser_adapter import BrowserAdapter
from .contracts import Capability, IssueCategory, PageObservation
from .runner import BudgetExpired
from .workflow_contracts import graphql_read_key, origin


OBSERVE = r"""({readiness, table, textRegion}) => {
  const visible = e => e.checkVisibility() && e.getClientRects().length > 0;
  const text = e => (e.innerText || e.textContent || '').trim().replace(/\s+/g, ' ');
  const labelText = e => {
    const copy = e.cloneNode(true);
    copy.querySelectorAll('input,textarea,select,button').forEach(child => child.remove());
    return text(copy);
  };
  const label = e => {
    const names = (e.getAttribute('aria-labelledby') || '').split(/\s+/)
      .map(id => document.getElementById(id)).filter(Boolean).map(text).join(' ');
    return names || e.getAttribute('aria-label') || Array.from(e.labels || [], labelText).join(' ')
      || (e.matches('button,a,[role]') ? text(e) : '') || e.getAttribute('placeholder')
      || (e.matches('input[type=submit],input[type=button]') ? e.value : '') || '';
  };
  const eligible = [...document.querySelectorAll('a[href],button,input,textarea,select,[role=button],[role=link],[role=checkbox],[role=switch]')]
    .filter(e => visible(e) && !e.matches('input[type=hidden],input[type=file]'));
  const elements = eligible.slice(0,60);
  const linkGroups = new Map();
  const statuses = [...document.querySelectorAll('[role=status]')]
    .filter(e => visible(e) && !e.closest('[aria-busy=true]'));
  const statusText = statuses.map(text).filter(Boolean).join(' ');
  let bodyText = document.body?.innerText || '';
  let textRegionState = null;
  if (textRegion) {
    let regions = [];
    try { regions = [...document.querySelectorAll(textRegion)].filter(visible); } catch {}
    textRegionState = regions.length === 1 ? 'complete' : regions.length ? 'ambiguous' : 'missing';
    bodyText = regions.length === 1 ? regions[0].innerText : '';
  }
  const tableData = () => {
    const displayText = node => (node.innerText ?? '').trim().replace(/\s+/g,' ');
    const labelOf = t => t.getAttribute('aria-label') || (t.caption ? displayText(t.caption) : label(t));
    const candidates = [...document.querySelectorAll('table')].filter(t =>
      visible(t) && (!table.name || labelOf(t) === table.name));
    if (candidates.length !== 1) return {state:candidates.length ? 'ambiguous' : 'missing'};
    const selected = candidates[0];
    const name = labelOf(selected).slice(0,160);
    const rows = [];
    for (const row of selected.rows) {
      if (visible(row)) rows.push(row);
      if (rows.length === table.max_rows + 2) break;
    }
    const heading = rows[0];
    if (!heading || !heading.cells.length || heading.cells.length > 32 ||
        [...heading.cells].some(cell => cell.tagName !== 'TH' || cell.colSpan !== 1 || cell.rowSpan !== 1) ||
        (selected.tHead && selected.tHead.rows.length !== 1)) {
      return {state:'unsupported', name};
    }
    const headings = [...heading.cells].map(displayText);
    const indexes = table.columns.map(column => headings.indexOf(column));
    if (table.columns.some((column, i) => indexes[i] < 0 ||
        headings.lastIndexOf(column) !== indexes[i] || !visible(heading.cells[indexes[i]]))) {
      return {state:'unsupported', name};
    }
    const values = [];
    for (const row of rows.slice(1, 1 + table.max_rows)) {
      if (row.cells.length !== headings.length ||
          [...row.cells].some(cell => cell.colSpan !== 1 || cell.rowSpan !== 1) ||
          indexes.some(index => !visible(row.cells[index]))) return {state:'unsupported', name};
      const projected = indexes.map(index => displayText(row.cells[index]));
      if (projected.some(cell => cell.length > 160)) return {state:'truncated', name};
      values.push(projected);
    }
    return {state:rows.length - 1 > table.max_rows ? 'truncated' : 'complete',
      name, columns:table.columns, rows:values};
  };
  return { elements, statusText: statusText.slice(0,1000), title: document.title, text: bodyText.slice(0,4000),
    extras: {
      document_ready: readiness ? document.readyState !== 'loading' : null,
      text_region_state: textRegionState,
      loading: readiness ? [...document.querySelectorAll('[aria-busy=true]')].some(visible) : null,
      truncated_projections: readiness ? [
        ...(eligible.length > 60 ? ['controls'] : []),
        ...(statusText.length > 1000 ? ['status_text'] : []),
        ...(bodyText.length > 4000 ? ['visible_text'] : [])
      ] : [],
      table: table ? tableData() : null
    },
    controls: elements.map(e => {
      const tag = e.tagName.toLowerCase();
      const type = tag === 'button' && e.type === 'submit' && !e.form ? 'button' :
        tag === 'input' || tag === 'button' ? e.type : '';
      const role = e.getAttribute('role') || ({a:'link',button:'button',select:'combobox',textarea:'textbox'})[tag]
        || ({checkbox:'checkbox',radio:'radio',submit:'button',button:'button',number:'spinbutton'})[type] || 'textbox';
      const localLink = tag === 'a' && e.origin === location.origin && !e.target;
      if (localLink && !linkGroups.has(e.href)) linkGroups.set(e.href, linkGroups.size);
      return { role, label: label(e).slice(0,160), input_type: type,
        external_navigation: tag === 'a' && e.hasAttribute('href') && e.origin !== location.origin,
        link_group: localLink ? linkGroups.get(e.href) : null,
        form: e.form ? (e.form.getAttribute('aria-label') || e.form.getAttribute('id') || e.form.getAttribute('name') ||
          'form ' + (Array.from(document.forms).indexOf(e.form) + 1)).slice(0,160) : null,
        filled: role === "textbox" || role === "spinbutton" ? Boolean(e.value) : null,
        disabled: e.matches(':disabled') || Boolean(e.closest('[aria-disabled=true]')),
        checked: e.matches('input[type=checkbox],input[type=radio]') ? e.checked :
          e.hasAttribute('aria-checked') ? e.getAttribute('aria-checked') === 'true' : null,
        options: tag === 'select' ? [...e.options].slice(0,40).map(o => o.label) : [],
        selected: tag === 'select' ? e.selectedOptions[0]?.label || null : null };
    })
  };
}"""


class RecoverableAction(RuntimeError):
    pass


class UncertainSubmission(RuntimeError):
    pass


class FunctionalBrowser(BrowserAdapter):
    def __init__(self, config, target, board, store, session_names, credentials, *,
                 retain_fixture_data=False, browser_read_origins=(), browser_graphql_reads=()):
        super().__init__(config, target, board, store)
        self.session_names = session_names
        self.credentials = credentials
        self.deep = None
        self.startup_error = None
        self.presenter = None
        self.replay_actions = []
        self.retain_fixture_data = retain_fixture_data
        self.submission_requests = 0
        self.submission_outcome_uncertain = False
        self.sessions = {}
        self.refs = {}
        self.snapshot = None
        self.generation = 0
        self.status = {}
        self.active = ""
        self.submission_page = None
        self.post_allowed = False
        self.post_uncertain = False
        self.document_read_timed_out = False
        self.deadline = time.monotonic() + config.max_seconds
        self.allowed_origin = origin(target.url)
        self.browser_read_origins = {origin(url) for url in browser_read_origins}
        self.browser_graphql_reads = {(read.path, graphql_read_key(read.query), tuple(sorted(read.variables.items())))
                                      for read in browser_graphql_reads}
        self.reported_external_reads = set()

    def check_stop(self):
        if self.config.stop_file and self.config.stop_file.exists():
            raise BudgetExpired("Stopped by user", category=IssueCategory.CANCELLATION, code="user_cancelled")
        if time.monotonic() >= self.deadline:
            raise BudgetExpired("Run time budget exhausted", code="time_budget_exhausted")

    def timeout(self, limit=4):
        self.check_stop()
        return max(1, int(min(limit, self.deadline - time.monotonic()) * 1000))

    def record_tool_event(self, event):
        self.board.action_history.append(event)
        self.store.append("tool_events.jsonl", event)
        if self.presenter is not None:
            role = event["proposal"]["agent"]
            activity = self.board.agent_status.setdefault(role, {})
            activity.update(status="ACTIVE", actions=activity.get("actions", 0) + 1,
                            last_tool=event["proposal"]["tool"])
            for other, state in self.board.agent_status.items():
                if other != role:
                    state["status"] = "WAITING"
            try:
                self.store.save()
            except OSError:
                pass

    def setup(self):
        if self.deep is not None:
            self.deep.setup()
        try:
            self.setup_sessions()
        except Error as exc:
            if self.deep is None:
                raise
            self.startup_error = exc

    def setup_sessions(self):
        self.open_browser()
        for name in self.session_names:
            context = self.browser.new_context(accept_downloads=False, service_workers="block",
                                   locale=self.config.browser_locale)
            context.route("**/*", self.route_request)
            self.sessions[name] = context.new_page()
        self.board.capabilities.add(Capability.BROWSER)
        if any(self.credentials.values()):
            self.board.capabilities.add(Capability.AUTHENTICATION)

    def route_request(self, route):
        request = route.request
        if origin(request.url) != self.allowed_origin:
            self.route_external_read(route)
            return
        options = {}
        reviewed_read = self.is_reviewed_graphql_read(request)
        if request.method == "POST":
            if not reviewed_read:
                if not self.post_allowed or request.frame.page != self.submission_page:
                    route.abort()
                    return
                self.post_allowed = False
                self.submission_requests += 1
                if self.deep is not None and self.deep.note_post(request.url):
                    options["headers"] = {**request.all_headers(), "x-qa-run": self.deep.marker}
        elif request.method not in {"GET", "HEAD"}:
            route.abort()
            return
        # Follow allowed HTTP redirects in Chromium after checking each Location.
        try:
            limit = 4 if request.method == "POST" else 12
            response = route.fetch(max_redirects=0, max_retries=0, timeout=self.timeout(limit), **options)
        except (Error, BudgetExpired) as exc:
            if request.method == "POST" and not reviewed_read:
                self.post_uncertain = self.submission_outcome_uncertain = True
            elif (isinstance(exc, TimeoutError) and request.is_navigation_request()
                  and request.resource_type == "document" and request.frame == self.page.main_frame):
                self.document_read_timed_out = True
            route.abort()
            return
        try:
            location = response.headers.get("location")
            if reviewed_read and 300 <= response.status < 400:
                route.abort()
            elif 300 <= response.status < 400 and location and origin(urljoin(request.url, location)) != self.allowed_origin:
                route.abort()
            elif 300 <= response.status < 400 and location and request.method == "POST" and response.status in {307, 308}:
                # Do not forward a POST through a redirect after it may have committed.
                self.post_uncertain = self.submission_outcome_uncertain = True
                route.abort()
            else:
                route.fulfill(response=response)
        finally:
            response.dispose()

    def is_reviewed_graphql_read(self, request):
        if (not self.browser_graphql_reads or request.method != "POST"
                or request.resource_type not in {"fetch", "xhr"} or origin(request.url) != self.allowed_origin):
            return False
        url = urlsplit(request.url)
        raw = request.post_data
        if (url.query or request.headers.get("content-type", "").split(";")[0] != "application/json"
                or not raw or len(raw) > 8192):
            return False
        try:
            payload = json.loads(raw)
        except ValueError:
            return False
        entries = payload if isinstance(payload, list) else [payload]
        if not 1 <= len(entries) <= 8:
            return False
        for item in entries:
            if (not isinstance(item, dict) or not item.keys() <= {"query", "variables", "operationName", "extensions"}
                    or item.get("extensions") not in (None, {})
                    or item.get("operationName") not in (None, "") or not isinstance(item.get("query"), str)):
                return False
            variables = item.get("variables")
            if variables is None:
                variables = {}
            if not isinstance(variables, dict) or any(not isinstance(value, str) for value in variables.values()):
                return False
            key = url.path, graphql_read_key(item["query"]), tuple(sorted(variables.items()))
            if key not in self.browser_graphql_reads:
                return False
        return True

    def route_external_read(self, route):
        request = route.request
        url = urlsplit(request.url)
        dependency = origin(request.url)
        if request.resource_type not in {"fetch", "xhr"} or request.method not in {"GET", "HEAD"}:
            route.abort()
            return
        if dependency not in self.browser_read_origins or url.username is not None or url.password is not None:
            self.record_external_read("browser_read_origin_blocked", url)
            route.abort()
            return
        # These reviewed dependencies provide public data. The independent client
        # never forwards browser cookies, credentials, or referrers.
        headers = {name: value for name, value in request.headers.items() if name in {"origin", "accept"}}
        try:
            with httpx.stream(request.method, request.url, headers=headers,
                              timeout=self.timeout(12) / 1000, follow_redirects=False) as response:
                if response.is_redirect:
                    self.record_external_read("browser_read_redirect_blocked", url)
                    route.abort()
                    return
                body = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    self.check_stop()
                    body.extend(chunk)
                    if len(body) > 2_000_000:
                        self.record_external_read("browser_read_response_limit", url)
                        route.abort()
                        return
                response_headers = {name: value for name, value in response.headers.items()
                                    if name in {"content-type", "access-control-allow-origin",
                                                "access-control-expose-headers"}}
                route.fulfill(status=response.status_code, headers=response_headers, body=bytes(body))
                self.record_external_read("browser_read_response", url, response.status_code)
        except (httpx.HTTPError, BudgetExpired):
            self.record_external_read("browser_read_transport_failed", url)
            route.abort()

    def record_external_read(self, event, url, status=None):
        scheme, host, port = origin(url.geturl())
        key = (event, scheme, host, port, status)
        if key not in self.reported_external_reads and len(self.reported_external_reads) < 32:
            self.reported_external_reads.add(key)
            self.store.append("browser_events.jsonl", {"event": event, "scheme": scheme,
                                                       "host": host, "port": port, "status": status})

    def session(self, name):
        self.active = name
        self.page = self.sessions[name]
        if self.page.url == "about:blank":
            self.open_start_page()

    def open_start_page(self):
        for attempt in (1, 2):
            try:
                self.navigate()
                return
            except Error as exc:
                if not (isinstance(exc, TimeoutError) or self.document_read_timed_out):
                    raise
                self.check_stop()
                if attempt == 1:
                    self.store.append("browser_events.jsonl", {"event": "initial_navigation_retry",
                        "message": "The website took too long to open. Retrying the start page once."})
        message = ("Setup blocked: The website did not finish opening within 12 seconds on either attempt. "
                   "Check that the project URL opens, then try the run again.")
        self.store.append("errors.jsonl", {"error_type": "TimeoutError", "stage": "initial navigation",
                                          "message": message})
        raise BudgetExpired(message, category=IssueCategory.CONFIGURATION_ENVIRONMENT,
                            code="initial_navigation_timeout")

    def navigate(self, reload=False):
        if self.presenter is not None:
            self.presenter.pointer_page = None
        self.document_read_timed_out = False
        options = {"wait_until": "domcontentloaded", "timeout": self.timeout(12)}
        response = self.page.reload(**options) if reload else self.page.goto(str(self.target.url), **options)
        if response is not None:
            self.status[self.active] = response.status

    def inspect(self, step=None, *, preview=True):
        try:
            return self._inspect(step, preview)
        except Error as error:
            if not any(message in str(error) for message in
                       ("Execution context was destroyed", "Cannot find context with specified id")):
                raise
            self.snapshot = None
            self.page.wait_for_load_state("domcontentloaded", timeout=self.timeout())
            return self._inspect(step, preview=False)

    def _inspect(self, step, preview):
        self.check_stop()
        if preview and self.presenter is not None:
            self.presenter.preview(self.page, self.active, self.deadline - time.monotonic())
        table = step.table if step else None
        previous, self.snapshot = self.snapshot, self.page.evaluate_handle(OBSERVE, {
            "readiness": bool(step and (step.readiness or step.field == "visible_control"
                                         or step.match in {"contains_all", "in_order"})),
            "table": table.model_dump() if table else None,
            "textRegion": step.text_region if step else None,
        })
        if previous:
            previous.dispose()
        self.generation += 1
        raw = self.snapshot.get_property("controls")
        try:
            controls = raw.json_value()
        finally:
            raw.dispose()
        title = self.snapshot.get_property("title")
        visible_text = self.snapshot.get_property("text")
        status_text = self.snapshot.get_property("statusText")
        extras = self.snapshot.get_property("extras")
        try:
            self.refs = {f"g{self.generation}-{i}": (i, item) for i, item in enumerate(controls)}
            return PageObservation(url=self.page.url, status=self.status.get(self.active, 0),
                                   title=title.json_value(), visible_text=visible_text.json_value(), status_text=status_text.json_value(),
                                   controls=[{"ref": ref, **item} for ref, (_, item) in self.refs.items()],
                                   **extras.json_value())
        finally:
            title.dispose()
            visible_text.dispose()
            status_text.dispose()
            extras.dispose()

    def readiness_sample(self, step, remaining_seconds):
        """Read readiness in one page operation without refreshing action handles or the preview."""
        timeout = self.timeout(min(remaining_seconds, .5))
        table = step.table.model_dump() if step.table else None
        handle = self.page.wait_for_function(
            f"(args) => {{ const {{elements, ...sample}} = ({OBSERVE})(args); return sample; }}",
            arg={"readiness": True, "table": table, "textRegion": step.text_region}, timeout=timeout)
        try:
            sample = handle.json_value()
        finally:
            handle.dispose()
        return PageObservation(
            url=self.page.url, status=self.status.get(self.active, 0), title=sample["title"],
            visible_text=sample["text"], status_text=sample["statusText"],
            controls=[{"ref": "", **control} for control in sample["controls"]], **sample["extras"])

    def perform(self, action, data, expected, field, match):
        name = action.action
        timeout = self.timeout()
        if name in {"navigate", "reload"}:
            self.navigate(reload=name == "reload")
            return
        if name == "wait":
            value = self.page.wait_for_function(r"""({expected, field, match}) => {
              const statusText = () => [...document.querySelectorAll('[role=status]')]
                .filter(e => e.checkVisibility() && e.getClientRects().length && !e.closest('[aria-busy=true]'))
                .map(e => (e.innerText || e.textContent || '').trim().replace(/\s+/g, ' '))
                .filter(Boolean).join(' ').slice(0,1000);
              const value = field === 'status_text' ? statusText() : field === 'path' ? location.pathname
                : field === 'url' ? location.href : field === 'title' ? document.title : document.body?.innerText || '';
              if (match === 'nonempty') return Boolean(value.trim());
              return match === 'equals' ? value === expected : value.includes(expected);
            }""", arg={"expected": expected, "field": field, "match": match}, timeout=timeout)
            value.dispose()
            return
        self._element_action(action, data, timeout)

    def _element_action(self, action, data, timeout):
        if action.ref not in self.refs:
            raise RecoverableAction("Control reference is stale; observe the current page")
        index, control = self.refs[action.ref]
        elements = self.snapshot.get_property("elements")
        try:
            element = elements.get_property(str(index))
        finally:
            elements.dispose()
        try:
            if not element.evaluate("(e) => e.isConnected && e.checkVisibility()"):
                raise RecoverableAction("Control was replaced; observe the current page")
            if control["disabled"]:
                raise RecoverableAction("Control is disabled")
            name = action.action
            role = control["role"]
            input_type = control["input_type"]
            if name == "fill" and role in {"textbox", "spinbutton"}:
                credentials = self.credentials.get(self.active, {})
                if input_type == "password":
                    if action.data_key != "password" or "password" not in credentials:
                        raise RecoverableAction("Password input requires the session password alias")
                    value = credentials["password"]
                elif input_type in {"text", "email", "search", "tel", "url", "number", "date", ""}:
                    value = credentials.get("username", data.get("username")) if action.data_key == "username" else data.get(action.data_key)
                    if value is None:
                        raise RecoverableAction("Unknown approved input alias")
                else:
                    raise RecoverableAction("Unsupported input type")
                if element.evaluate("(field, expected) => field.value === expected", value):
                    raise RecoverableAction("This field already has the requested value; choose the next control")
                self.preview_pointer(element)
                element.as_element().fill(value, timeout=timeout)
            elif name == "select" and role == "combobox" and action.data_key in data:
                self.preview_pointer(element)
                element.as_element().select_option(label=data[action.data_key], timeout=timeout)
            elif name == "toggle" and role in {"checkbox", "radio", "switch"}:
                control_element = element.as_element()
                if input_type in {"checkbox", "radio"}:
                    self.preview_pointer(element)
                    control_element.set_checked(action.checked, timeout=timeout)
                elif control["checked"] != action.checked:
                    self.preview_pointer(element)
                    control_element.click(timeout=timeout)
            elif name == "click" and role in {"link", "button"} and input_type != "submit":
                if control.get("external_navigation"):
                    raise RecoverableAction("This link leaves the reviewed browser origin")
                self.preview_pointer(element)
                element.as_element().click(timeout=timeout)
            elif name == "submit" and role == "button":
                self.preview_pointer(element)
                self._submit(element.as_element(),timeout)
            else:
                raise RecoverableAction("Action is incompatible with this control")
        finally:
            element.dispose()

    def preview_pointer(self, element):
        if self.presenter is not None:
            self.presenter.move_pointer(self.page, element.as_element(), self.timeout())

    def _submit(self, element, timeout):
        self.submission_page = self.page
        self.post_allowed = True
        self.post_uncertain = False
        try:
            # Register before clicking so a fast JavaScript request and its response
            # cannot race creation of the listener or revocation of the POST permit.
            clicked = False
            try:
                with self.page.expect_response(
                    lambda response: response.request.method == "POST" and origin(response.url) == self.allowed_origin
                    and not self.is_reviewed_graphql_read(response.request),
                    timeout=min(2500, timeout),
                ):
                    element.click(timeout=timeout)
                    clicked = True
            except TimeoutError:
                if not clicked or not self.post_allowed:
                    self.post_uncertain = True
            if self.post_uncertain:
                raise UncertainSubmission("Submission response unavailable; do not replay")
        except Error as exc:
            self.submission_outcome_uncertain = True
            raise UncertainSubmission("Submission outcome is uncertain; reconcile through observation only") from exc
        finally:
            self.post_allowed = False
            self.submission_page = None

    def cleanup(self):
        """Close browser contexts and report the separate data disposition."""
        result = {"outcome": "PASS", "records": [], "reservations_released": True}
        if self.submission_outcome_uncertain:
            disposition = "UNRESOLVED"
        elif not self.submission_requests:
            disposition = "NO_SUBMISSION_OBSERVED"
        elif self.retain_fixture_data:
            disposition = "RETENTION_INTENDED"
        else:
            disposition = "UNRESOLVED"
        result["application_data"] = {
            "outcome": disposition, "authorized_post_attempts": self.submission_requests,
            "removal_verified": False,
        }
        try:
            if self.deep is not None:
                self.deep.cleanup(result)
        finally:
            browser_outcome = "PASS"
            try:
                super().cleanup()
            except Exception as exc:
                browser_outcome = result["outcome"] = "INCONCLUSIVE"
                result["error_type"] = type(exc).__name__
            audit = self.deep.server_session_audit_status() if self.deep is not None else None
            result["browser_sessions"] = {
                "outcome": browser_outcome,
                "contexts_opened": len(self.sessions),
                "server_session_revocation": audit or ("NOT_VERIFIED" if self.credentials else "NOT_REQUESTED"),
            }
        return result
