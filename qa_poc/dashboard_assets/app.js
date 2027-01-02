'use strict';
const paths={grid:'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',history:'M3 11a9 9 0 1 1 2.5 7 M3 4v7h7 M12 7v5l3 2',sliders:'M4 7h16 M4 17h16 M8 4v6 M16 14v6',lock:'M6 10h12v11H6z M8 10V7a4 4 0 0 1 8 0v3',globe:'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0 M3 12h18 M12 3c-5 5-5 13 0 18 5-5 5-13 0-18',play:'m8 4 12 8-12 8Z',stop:'M6 6h12v12H6z',browser:'M3 4h18v16H3z M3 9h18 M6 6.5h.1 M9 6.5h.1',expand:'M8 3H3v5 M16 3h5v5 M21 16v5h-5 M3 16v5h5',cursor:'m5 3 14 10-7 1-3 6Z',report:'M6 3h9l4 4v14H6z M14 3v5h5 M9 12h7 M9 16h5',users:'M14 7a3 3 0 1 1-6 0 3 3 0 0 1 6 0 M4 20v-2a6 6 0 0 1 12 0v2 M17 4a3 3 0 0 1 0 6 M19 14a5 5 0 0 1 2 4v2',database:'M3 6c0-4 18-4 18 0s-18 4-18 0v12c0 4 18 4 18 0V6 M3 12c0 4 18 4 18 0',check:'m5 12 4 4L19 6',spark:'m12 3 2 6 7 3-7 3-2 6-2-6-7-3 7-3Z',save:'M4 3h13l4 4v14H3V3z M7 3v6h10V3 M7 21v-7h10v7',refresh:'M21 10a9 9 0 0 0-15-6L3 7 M3 2v5h5 M3 14a9 9 0 0 0 15 6l3-3 M21 22v-5h-5',close:'m6 6 12 12 M6 18 18 6',code:'m8 6-6 6 6 6 M16 6l6 6-6 6 M14 3l-4 18',shield:'m12 3 8 3v6c0 5-8 9-8 9S4 17 4 12V6z M8 12l3 3 5-6',search:'M16 10a6 6 0 1 1-12 0 6 6 0 0 1 12 0 M15 15l6 6'};
const icon=name=>`<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="${paths[name]||paths.check}"/></svg>`;
const $=id=>document.getElementById(id), esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
document.querySelectorAll('[data-icon]').forEach(node=>node.innerHTML=icon(node.dataset.icon));
const agents=[['ui_explorer','UI explorer','Browser interactions & journeys','browser','ui'],['api_explorer','API explorer','Endpoints & response contracts','code','api'],['auth_db_explorer','Auth & database','Access controls & data integrity','shield','auth'],['diagnosis','Diagnosis','Evidence, reproduction & source','search','diagnosis']];
const state={projects:[],defaults:{},inherited:{},projectId:null,runId:null,currentRunId:null,snapshot:null,source:null,filter:'all',runs:[],busy:false,frameUrl:null,lastFrame:null,formDirty:false,view:'workspace',eventKey:''};
const active=()=>state.snapshot&&['STARTING','RUNNING','STOPPING'].includes(state.snapshot.status);
const format=n=>Number(n||0).toLocaleString(), title=value=>String(value||'').replaceAll('_',' ').replace(/\b\w/g,c=>c.toUpperCase());
function notify(message,error=false){$('notice').textContent=message;$('notice').classList.toggle('error',error);$('notice').hidden=false;}
async function api(url,method='GET',data){const response=await fetch(url,{method,headers:{'Content-Type':'application/json'},body:data===undefined?undefined:JSON.stringify(data)});let value;try{value=await response.json();}catch{throw Error('The dashboard connection was interrupted.');}if(!response.ok)throw Error(typeof value.detail==='string'?value.detail:'Check the configuration values and try again.');return value;}
function showView(view){state.view=view;document.querySelectorAll('.view').forEach(node=>node.hidden=node.id!==`${view}-view`);document.querySelectorAll('[data-view]').forEach(node=>node.classList.toggle('active',node.dataset.view===view));$('breadcrumb-name').textContent={workspace:'Run workspace',setup:'Project settings',history:'Test runs'}[view];window.scrollTo({top:0,behavior:'instant'});if(view==='history')loadRuns().catch(e=>notify(e.message,true));}
document.querySelectorAll('[data-view]').forEach(node=>node.addEventListener('click',()=>showView(node.dataset.view)));
$('configure').addEventListener('click',()=>showView('setup'));$('back-workspace').addEventListener('click',()=>showView('workspace'));
function currentProject(){return state.projects.find(p=>p.id===state.projectId);}
function updateProjects() {
  const project = currentProject();
  $('project-picker').innerHTML = '<option value="">Select a project</option>' +
    state.projects.map(p => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('');
  $('project-picker').value = state.projectId || '';
  $('project-name').textContent = project?.name || 'Select a project';
  $('target-url').textContent = project?.app_url || 'Configure a target to start testing';
  const scope = $('project-api-scope');
  scope.hidden = project?.kind !== 'browser';
  const count = (project?.browser_verification?.checks || []).filter(check => check.layer === 'api').length;
  scope.textContent = count ? `${count} API ${count === 1 ? 'check' : 'checks'} configured` : 'Browser only · No API checks configured';
  updateControls();
}
const projectForm = $('project-form');
const approved = $('generic-approved');
const apiChecks = $('api-checks');
let verificationOrder = [];
function revealField(field) {
  for (let node = field.parentElement; node; node = node.parentElement) {
    if (node.tagName === 'DETAILS') node.open = true;
  }
}
projectForm.addEventListener('invalid', event => revealField(event.target), true);
const projectJson = (id, fallback = null) => {
  const value = $(id).value.trim();
  if (!value) return fallback;
  try { return JSON.parse(value); }
  catch { revealField($(id)); $(id).focus(); throw Error(`Use valid JSON in ${$(id).closest('label').firstChild.textContent.trim()}.`); }
};
function fillRequest(request) {
  $('generic-objective').value = request?.objective.description || '';
  $('generic-expected').value = request?.objective.expected_outcomes.join('\n') || '';
  $('generic-sessions').value = request?.sessions.join(', ') || 'default';
  $('generic-submit').checked = Boolean(request?.allow_submit);
  $('generic-read-origins').value = (request?.browser_read_origins || []).join(', ');
  $('generic-data').value = JSON.stringify(request?.objective.test_data || {}, null, 2);
}
function addApiRow(check) {
  const row = $('api-check-template').content.firstElementChild.cloneNode(true);
  const fields = {
    id: check.id, path: check.path, status: check.status,
    expected: check.status_only ? '' : JSON.stringify(check.expected),
    field: check.field?.length ? JSON.stringify(check.field) : '',
    match: check.match || 'equals', session: check.session || '',
    depends_on: check.depends_on?.join(', ') || '',
    after_browser_step: check.after_browser_step || '',
    response_contract: check.response_contract ? JSON.stringify(check.response_contract) : '',
  };
  for (const [name, value] of Object.entries(fields)) row.querySelector(`[data-api-field="${name}"]`).value = value;
  row.dataset.item = check.item ? 'true' : 'false';
  apiChecks.append(row);
  return row;
}
function fillVerification(profile) {
  const {checks = [], api_token_env, openapi_path, api_session, ...advanced} = profile || {};
  apiChecks.replaceChildren();
  verificationOrder = checks.map(check => check.id);
  for (const check of checks) {
    if (check.layer === 'api') addApiRow(check);
  }
  const remaining = checks.filter(check => check.layer !== 'api');
  if (remaining.length) advanced.checks = remaining;
  $('api-token-ref').value = api_token_env || '';
  $('api-openapi-path').value = openapi_path || '';
  $('api-default-session').value = api_session || '';
  $('generic-verification').value = Object.keys(advanced).length ? JSON.stringify(advanced, null, 2) : '';
}
function verificationProfile() {
  const advanced = projectJson('generic-verification', {});
  if (!advanced || Array.isArray(advanced) || typeof advanced !== 'object' ||
      ('checks' in advanced && !Array.isArray(advanced.checks))) {
    throw Error('Enter an object with an optional checks array in Additional verification settings.');
  }
  const checks = [...(advanced.checks || [])];
  for (const row of apiChecks.children) {
    const get = name => row.querySelector(`[data-api-field="${name}"]`).value.trim();
    const id = get('id');
    const status = Number(get('status'));
    const statusOnly = get('expected') === '';
    let expected, field, responseContract;
    try {
      expected = statusOnly ? status : JSON.parse(get('expected'));
      field = get('field') ? JSON.parse(get('field')) : [];
      responseContract = get('response_contract') ? JSON.parse(get('response_contract')) : null;
    } catch {
      throw Error(`Use valid JSON for the expected value, field path and response contract in API check “${id}”.`);
    }
    if (!Array.isArray(field) || field.some(part => typeof part !== 'string' && !Number.isInteger(part))) {
      throw Error(`Use an array of JSON keys or indexes for API check “${id}”.`);
    }
    checks.push({id, layer:'api', path:get('path'), status, status_only:statusOnly,
      field, expected, match:get('match'), session:get('session') || null,
      ...(responseContract === null ? {} : {response_contract: responseContract}),
      ...(get('after_browser_step') ? {after_browser_step: get('after_browser_step')} : {}),
      item:row.dataset.item === 'true', depends_on:get('depends_on').split(',').map(name => name.trim()).filter(Boolean)});
  }
  const position = new Map(verificationOrder.map((id, index) => [id, index]));
  const rank = check => position.get(check?.id) ?? position.size;
  checks.sort((a, b) => rank(a) - rank(b));
  const connectionFields = {
    api_token_env: $('api-token-ref').value.trim(),
    openapi_path: $('api-openapi-path').value.trim(),
    api_session: $('api-default-session').value.trim(),
  };
  for (const [name, value] of Object.entries(connectionFields)) {
    if (value) advanced[name] = value;
  }
  if (checks.length) advanced.checks = checks;
  return Object.keys(advanced).length ? advanced : null;
}
$('add-api-check').addEventListener('click', () => {
  const existing = new Set([...apiChecks.querySelectorAll('[data-api-field="id"]')].map(input => input.value.trim()));
  let number = apiChecks.children.length + 1;
  while (existing.has(`api_${number}`)) number++;
  const row = addApiRow({id:`api_${number}`, path:'', status:200, status_only:true});
  row.querySelector('[data-api-field="path"]').focus();
  apiChecks.dispatchEvent(new Event('input', {bubbles:true}));
});
apiChecks.addEventListener('click', event => {
  if (!event.target.closest('[data-remove-api]')) return;
  event.target.closest('fieldset').remove();
  $('add-api-check').focus();
  apiChecks.dispatchEvent(new Event('input', {bubbles:true}));
});
function suggestedName() {
  try { return new URL(projectForm.elements.app_url.value).hostname.slice(0, 100); }
  catch { return ''; }
}

function renderPlan() {
  const raw = $('generic-plan').value.trim();
  const preview = $('plan-preview');
  preview.replaceChildren();
  let plan;
  try { plan = JSON.parse(raw); } catch { plan = null; }
  const valid = Array.isArray(plan?.steps) && plan.steps.length > 0 &&
    plan.steps.every(step => step?.goal && Array.isArray(step.actions));
  approved.disabled = !valid;
  if (!valid) approved.checked = false;
  $('approval-row').hidden = !valid;
  $('draft-label').textContent = raw ? 'Redraft plan' : 'Draft plan';
  $('review-status').textContent = valid ? plan.steps.length + (plan.steps.length === 1 ? ' step to review' : ' steps to review') :
    raw ? 'Check the plan JSON before approving.' : 'No plan yet';
  if (!valid) {
    preview.textContent = raw ? 'Open the editor to correct or replace the plan.' :
      'Draft a plan from your website and expected results, or import an existing plan below.';
    return;
  }
  const list = document.createElement('ol');
  for (const step of plan.steps) {
    const item = document.createElement('li');
    const goal = document.createElement('strong');
    goal.textContent = step.goal;
    const result = document.createElement('p');
    result.textContent = [title(step.field || 'visible_text'), (step.match || 'contains').replaceAll('_', ' '),
      typeof step.expected === 'string' ? step.expected : JSON.stringify(step.expected)].join(' ');
    const permissions = document.createElement('small');
    permissions.textContent = 'Allowed actions · ' + step.actions.join(', ');
    item.append(goal, result, permissions);
    const {goal: ignored, expected, field, match, actions, ...rules} = step;
    const detail = document.createElement('details');
    const summary = document.createElement('summary');
    summary.textContent = 'Step settings · ' + (step.id || 'unnamed') + (step.needs_login ? ' · Sign-in required' : '');
    const code = document.createElement('pre');
    code.textContent = JSON.stringify(rules, null, 2);
    detail.append(summary, code);
    item.append(detail);
    list.append(item);
  }
  preview.append(list);
}

function summarizeSettings() {
  const fields = projectForm.elements;
  const name = suggestedName();
  fields.name.placeholder = name || 'Defaults to the website hostname';
  const strategy = fields.mode.selectedOptions[0]?.textContent || '';
  $('strategy-summary').textContent = [fields.name.value.trim() || name, strategy].filter(Boolean).join(' · ');
  const sessions = $('generic-sessions').value;
  const extras = [$('generic-credentials').value.trim() && 'Account references',
    $('generic-data').value.trim() !== '{}' && 'Test data', $('generic-read-origins').value.trim() && 'External reads'];
  $('session-summary').textContent = [sessions, ...extras].filter(Boolean).join(' · ');
  const advanced = ['api-token-ref','api-default-session','api-openapi-path','generic-verification'].some(id => $(id).value.trim());
  const count = apiChecks.children.length;
  $('api-summary').textContent = [count && count + ' GET', advanced && 'Advanced settings'].filter(Boolean).join(' · ') || 'None';
  $('model-summary').textContent = fields.llm_provider.selectedOptions[0]?.textContent + ' · ' + fields.llm_model.value;
  $('limits-summary').textContent = fields.max_actions.value + ' actions · ' + fields.max_seconds.value + ' s · ' +
    format(fields.max_model_tokens.value) + ' tokens';
  $('run-summary').textContent = [strategy, $('generic-submit').checked ? 'Form submissions allowed' : 'No form submissions',
    count && count + ' API checks', advanced && 'Advanced checks configured', ...extras].filter(Boolean).join(' · ');
}

function showStrategy() {
  const mode = projectForm.elements.mode.value;
  $('strategy-fixed').hidden = mode !== 'fixed';
  $('strategy-seed').hidden = mode !== 'random';
  projectForm.elements.seed.disabled = mode !== 'random';
}
projectForm.elements.mode.addEventListener('change', showStrategy);
function fillForm(project) {
  for (const input of projectForm.elements) {
    if (!input.name) continue;
    if (input.hasAttribute('data-secret')) input.value = '';
    else if (input.type === 'checkbox') input.checked = Boolean(project[input.name]);
    else if (project[input.name] !== undefined) input.value = project[input.name];
  }
  if (!state.projectId) {
    projectForm.elements.app_url.value = '';
    projectForm.elements.name.value = '';
  }
  projectForm.elements.mode.value = project.mode || 'llm';
  $('fixed-actions').value = project.fixed?.length ? JSON.stringify(project.fixed, null, 2) : '';
  showStrategy();
  fillRequest(project.browser_request);
  $('generic-plan').value = project.browser_plan ? JSON.stringify(project.browser_plan, null, 2) : '';
  $('generic-credentials').value = Object.keys(project.browser_credentials || {}).length ?
    JSON.stringify(project.browser_credentials, null, 2) : '';
  fillVerification(project.browser_verification);
  projectForm.querySelectorAll('details[open]').forEach(node => node.open = false);
  renderPlan();
  summarizeSettings();
  approved.checked = false;
  const flags = project.secrets_configured || state.inherited;
  document.querySelectorAll('[data-secret-status]').forEach(node => {
    const configured = flags[node.dataset.secretStatus];
    node.textContent = configured ? 'Configured · Leave blank to keep the current value' : 'Not configured';
    projectForm.elements[node.dataset.secretStatus].placeholder = configured ? 'Saved securely' : 'Enter credential';
  });
  state.formDirty = false;
  $('save-status').textContent = state.projectId ? 'Project saved' : 'Save the project to run it';
}
function selectProject(id) {
  state.projectId = id || null;
  fillForm(currentProject() || state.defaults);
  updateProjects();
  localStorage.setItem('qa-project', state.projectId || '');
}
$('project-picker').addEventListener('change',e=>selectProject(e.target.value));$('new-project').addEventListener('click',()=>{selectProject(null);showView('setup');projectForm.elements.app_url.focus();});
projectForm.addEventListener('input', event => {
  if (event.target === approved) { updateControls(); return; }
  if (event.target === $('generic-plan')) renderPlan();
  else if ($('generic-plan').value.trim() && event.target.matches('[name=app_url],#generic-objective,#generic-expected,#generic-sessions,#generic-submit,#generic-read-origins,#generic-data')) {
    $('review-status').textContent = 'Inputs changed. Redraft or update the plan to match.';
  }
  summarizeSettings();
  state.formDirty = true;
  approved.checked = false;
  $('save-status').textContent = 'Unsaved changes';
  updateControls();
});
function browserRequest() {
  const previous = projectJson('generic-plan')?.request;
  return {
    target: {url: projectForm.elements.app_url.value},
    sessions: $('generic-sessions').value.split(',').map(name => name.trim()).filter(Boolean),
    allow_submit: $('generic-submit').checked,
    browser_read_origins: $('generic-read-origins').value.split(',').map(url => url.trim()).filter(Boolean),
    retain_fixture_data: previous?.retain_fixture_data ?? false,
    objective: {
      description: $('generic-objective').value.trim(),
      expected_outcomes: $('generic-expected').value.split('\n').map(line => line.trim()).filter(Boolean),
      test_data: projectJson('generic-data', {}),
    },
  };
}
async function saveProject({omitPlan = false} = {}) {
  if (!projectForm.reportValidity()) throw Error('Complete the required configuration fields.');
  const body = {kind:'browser', secret_updates: {}};
  for (const input of projectForm.elements) {
    if (!input.name || input.disabled) continue;
    if (input.hasAttribute('data-secret')) {
      if (input.value) body.secret_updates[input.name] = input.value;
    } else {
      body[input.name] = input.type === 'checkbox' ? input.checked :
        input.type === 'number' ? Number(input.value) : input.value;
    }
  }
  if (body.kind === 'browser') {
    body.fixed = body.mode === 'fixed' ? projectJson('fixed-actions', []) : [];
    body.browser_request = browserRequest();
    body.browser_plan = omitPlan ? null : projectJson('generic-plan');
    body.browser_credentials = projectJson('generic-credentials', {});
    body.browser_verification = verificationProfile();
  }
  const path = '/api/projects' + (state.projectId ? '/' + state.projectId : '');
  if (!body.name.trim()) body.name = suggestedName();
  const keepApproval = Boolean(body.browser_plan && approved.checked);
  projectForm.inert = true;
  let project;
  try { project = await api(path, state.projectId ? 'PUT' : 'POST', body); }
  finally { projectForm.inert = false; }
  state.projectId = project.id;
  const index = state.projects.findIndex(p => p.id === project.id);
  if (index < 0) state.projects.push(project);
  else state.projects[index] = project;
  fillForm(project);
  approved.checked = keepApproval;
  updateProjects();
  localStorage.setItem('qa-project', project.id);
  return project;
}
projectForm.addEventListener('submit', event => {
  event.preventDefault();
  projectAction(async () => { await saveProject(); notify('Project saved.'); });
});
$('generic-import').addEventListener('click', () => {
  try {
    const request = projectJson('generic-plan')?.request;
    if (!request?.target?.url || !request.objective) throw Error('Paste a browser plan with its request first.');
    projectForm.elements.app_url.value = request.target.url;
    fillRequest(request);
    $('generic-plan').dispatchEvent(new Event('input', {bubbles:true}));
    notify('Plan inputs loaded. Save the project and review the plan.');
  } catch (error) { notify(error.message, true); }
});
$('generic-draft').addEventListener('click', () => projectAction(async () => {
  $('draft-label').textContent = 'Drafting…';
  const previous = $('generic-plan').value;
  try {
    const project = await saveProject({omitPlan:true});
    const draft = await api(`/api/projects/${project.id}/draft`, 'POST', {});
    $('generic-plan').value = JSON.stringify(draft, null, 2);
    await saveProject();
    $('browser-objective-section').scrollIntoView({block:'nearest'});
    notify('Draft saved. Review the plan and approve it before starting.');
  } catch (error) {
    if (/key|credential/i.test(error.message)) {
      $('model-section').open = true;
      projectForm.elements.llm_api_key.focus();
    }
    if (!$('generic-plan').value) $('generic-plan').value = previous;
    $('generic-plan').dispatchEvent(new Event('input', {bubbles:true}));
    notify(error.message, true);
  }
}));
$('validate-project').addEventListener('click', () => projectAction(async () => {
  const button = $('validate-project');
  button.textContent = 'Checking…';
  try {
    const project = await saveProject();
    const result = await api(`/api/projects/${project.id}/validate`, 'POST', {});
    notify([result.message, ...(result.warnings || [])].join(' '));
  } finally { button.textContent = 'Verify connections'; }
}));
const needsSave = () => !state.projectId || state.formDirty;
function updateControls() {
  const anyActive = Boolean(state.currentRunId);
  $('start-run').disabled = anyActive || state.busy;
  $('start-run').title = needsSave() ? 'Save your project settings before starting' : '';
  $('settings-start').disabled = anyActive || state.busy || approved.disabled || !approved.checked;
  $('settings-start').textContent = needsSave() ? 'Save and start' : 'Start run';
  for (const id of ['project-picker', 'new-project', 'save-project', 'validate-project']) {
    $(id).disabled = state.busy;
  }
  $('generic-draft').disabled = state.busy;
  if (!state.busy) $('draft-label').textContent = $('generic-plan').value.trim() ? 'Redraft plan' : 'Draft plan';
  $('stop-run').disabled = !anyActive || state.busy || state.snapshot?.status === 'STOPPING';
  $('show-report').disabled = !state.snapshot?.report_available;
}
async function projectAction(action) {
  if (state.busy) return;
  state.busy = true;
  updateControls();
  try { await action(); }
  catch (error) { notify(error.message, true); }
  finally { state.busy = false; updateControls(); }
}
async function startProject() {
  const project = currentProject();
  if (project.kind === 'browser' && (!project.browser_plan || !approved.checked)) {
    showView('setup');
    const next = project.browser_plan ? approved : $('generic-draft');
    requestAnimationFrame(() => next.focus());
    notify(project.browser_plan ? 'Review the saved browser plan and check the approval box. Then select Start run.' :
      'Project saved. Draft or import a browser plan before starting.');
    return;
  }
  let result;
  try {
    result = await api(`/api/projects/${project.id}/start`, 'POST', {
      approved: approved.checked, review_token: project.review_token,
    });
  } catch (error) {
    showView('setup');
    throw error;
  }
  approved.checked = false;
  state.currentRunId = result.run_id;
  showView('workspace');
  notify('Run started. The agent is connecting to your application.');
  await selectRun(result.run_id);
  loadRuns().catch(() => {});
}
$('start-run').addEventListener('click', () => {
  if (needsSave()) {
    showView('setup');
    $('settings-start').focus({preventScroll:true});
    notify('Save your project settings before starting. Select Save and start when ready.');
    return;
  }
  projectAction(startProject);
});
$('settings-start').addEventListener('click', () => projectAction(async () => {
  if (needsSave()) await saveProject();
  await startProject();
}));
$('stop-run').addEventListener('click',async()=>{state.busy=true;updateControls();try{await api('/api/stop','POST',{});notify('Stop requested. The current operation will finish before test data is cleaned up.');if(state.currentRunId)await selectRun(state.currentRunId);}catch(error){notify(error.message,true);}finally{state.busy=false;updateControls();}});
function renderAgents(snapshot) {
  const status = snapshot?.agent_status || {};
  const isLive = active();
  const reviewedFinished = snapshot?.status === 'COMPLETED';
  const apiChecks = (snapshot?.assertions || []).filter(check => check.workflow_id === 'api');
  $('agent-grid').innerHTML = agents.map(([role, name, description, glyph, cls]) => {
    const info = status[role] || {};
    const label = !snapshot ? 'READY' : isLive ? info.status || 'WAITING' : info.actions ? 'FINISHED' : 'NOT RUN';
    let detail = info.last_tool ? title(info.last_tool) : 'Awaiting execution';
    if (role === 'api_explorer' && reviewedFinished && !info.actions) {
      detail = apiChecks.length ? 'API checks did not execute' : 'No API checks configured';
    }
    return `<article class="agent-card ${cls} ${isLive && label === 'ACTIVE' ? 'current' : ''}"><div class="agent-top"><span class="agent-icon">${icon(glyph)}</span><span class="badge ${esc(label)}">${esc(title(label))}</span></div><h3>${name}</h3><div class="agent-description">${description}</div><div class="agent-bottom"><strong>${format(info.actions)} ${info.actions === 1 ? 'action' : 'actions'}</strong><span class="agent-last" title="${esc(detail)}">${esc(detail)}</span></div></article>`;
  }).join('');
}
function evidenceLinks(runId,refs){return `<div class="evidence-list">${(refs||[]).map(ref=>`<a href="/api/runs/${encodeURIComponent(runId)}/artifacts/${ref.split('/').map(encodeURIComponent).join('/')}" target="_blank" rel="noopener">${esc(ref)}</a>`).join('')}</div>`;}
function renderEvents(snapshot){const events=(snapshot?.events||[]).filter(e=>state.filter==='all'||(e.proposal?.agent||e.agent)===state.filter);const key=JSON.stringify([events,state.filter]);if(key===state.eventKey)return;state.eventKey=key;const feed=$('activity-feed');const nearBottom=feed.scrollHeight-feed.scrollTop-feed.clientHeight<80;$('event-count').textContent=`${snapshot?.events?.length||0} events`;feed.innerHTML=events.length?events.map(event=>{const role=event.proposal?.agent||event.agent;const name=agents.find(a=>a[0]===role)?.[1]||'Run';const ok=event.result?.ok!==false&&event.kind!=='errors';const action=event.proposal?.tool?title(event.proposal.tool):title(event.event||event.error_type||'Event');const reason=event.proposal?.reason||event.message||(event.wait_seconds?`Retrying after ${event.wait_seconds.toFixed(1)} seconds`:'');const timeText=event.timestamp?new Date(event.timestamp).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit',second:'2-digit'}):'';return `<div class="event"><span class="event-symbol ${ok?'':'error'}">${icon(ok?'check':'close')}</span><div class="event-body"><div class="event-meta"><span class="event-agent">${esc(name)}</span><time>${esc(timeText)}</time></div><p><strong>${esc(action)}</strong>${event.result?' · '+(ok?'Executed':'Inconclusive'):''}</p>${reason?`<p>${esc(reason)}</p>`:''}${event.result?`<details><summary>View observation</summary><pre>${esc(JSON.stringify(event.result.observation,null,2))}</pre>${evidenceLinks(snapshot.run_id,event.result.evidence_refs)}</details>`:''}</div></div>`;}).join(''):'<div class="empty-state">No activity for this selection yet.</div>';if(nearBottom)feed.scrollTop=feed.scrollHeight;}
document.querySelectorAll('[data-agent]').forEach(button=>button.addEventListener('click',()=>{state.filter=button.dataset.agent;document.querySelectorAll('[data-agent]').forEach(node=>node.classList.toggle('active',node===button));renderEvents(state.snapshot);}));
function renderSnapshot(snapshot){state.snapshot=snapshot;const isLive=active();if(isLive)state.currentRunId=snapshot.run_id;else if(state.currentRunId===snapshot.run_id)state.currentRunId=null;$('run-state').textContent=title(snapshot.status);$('run-state').className='badge '+snapshot.status;$('run-meta').textContent=[snapshot.metadata?.project_name,snapshot.run_id].filter(Boolean).join(' · ')+' · '+(snapshot.started_at?new Date(snapshot.started_at).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'}):'Connecting');renderAgents(snapshot);renderEvents(snapshot);$('feed-status').textContent=isLive?'Connected':'Run ended';$('browser-url').textContent=snapshot.metadata?.app_url||currentProject()?.app_url||'Target browser';$('browser-live').classList.toggle('live',isLive&&Boolean(snapshot.frame));const hasFrame=Boolean(snapshot.frame);$('browser-frame').hidden=!hasFrame;$('browser-empty').hidden=hasFrame;$('frame-status').textContent=hasFrame?(isLive?'Live · ':'Last frame · ')+new Date(snapshot.frame.captured_at*1000).toLocaleTimeString():isLive?'Connecting to the browser…':'No browser frames captured';if(hasFrame&&state.lastFrame!==snapshot.frame.captured_at){state.lastFrame=snapshot.frame.captured_at;refreshFrame();}renderPointer();const checks=snapshot.assertions||[];const count=outcome=>checks.filter(c=>c.outcome===outcome).length;$('pass-count').textContent=count('PASS');$('fail-count').textContent=count('FAIL');$('blocked-count').textContent=count('BLOCKED')+count('INCONCLUSIVE');$('actions-used').textContent=format((snapshot.budgets.actions || 0) + (snapshot.budgets.api_requests || 0) + (snapshot.budgets.database_reads || 0))+(snapshot.metadata?.limits?' / '+format(snapshot.metadata.limits.actions):'');$('tokens-used').textContent=format(snapshot.budgets.model_tokens);$('execution-mode').textContent={browser_llm:'Model agents',browser_fixed:'Fixed regression',browser_random:'Random permitted actions',browser_adaptive:'Local adaptive'}[snapshot.mode]||'Connecting';$('check-list').innerHTML=checks.map(c=>`<div class="check-item ${esc(c.outcome)}">${icon(c.outcome==='PASS'?'check':c.outcome==='FAIL'?'close':'history')}<span>${esc(title(c.rule_id))}</span><span class="badge ${esc(c.outcome)}">${esc(c.outcome)}</span></div>`).join('');$('result-subtitle').textContent=snapshot.stop_reason||(isLive?'Checks update as the agents collect evidence':'Evidence-backed checks across every layer');updateControls();}
function renderPointer() {
  const image = $('browser-frame');
  const pointer = state.snapshot?.frame?.pointer;
  const cursor = $('live-pointer');
  if (image.hidden || !image.naturalWidth || !pointer || !Number.isFinite(pointer.x) || !Number.isFinite(pointer.y)) {
    cursor.hidden = true;
    return;
  }
  const scale = Math.min(image.clientWidth / image.naturalWidth, image.clientHeight / image.naturalHeight);
  const width = image.naturalWidth * scale;
  const height = image.naturalHeight * scale;
  const left = (image.clientWidth - width) / 2 + pointer.x * width;
  const top = (image.clientHeight - height) / 2 + pointer.y * height;
  cursor.hidden = false;
  cursor.style.transform = `translate(${left}px, ${top}px) translate(-50%, -50%)`;
}
$('browser-frame').addEventListener('load', renderPointer);
new ResizeObserver(renderPointer).observe($('browser-viewport'));
async function refreshFrame(){if(!state.runId||!state.snapshot?.frame||state.frameBusy)return;state.frameBusy=true;const runId=state.runId;try{const response=await fetch(`/api/runs/${runId}/frame?t=${Date.now()}`);if(!response.ok)return;const blob=await response.blob();if(state.runId!==runId)return;const url=URL.createObjectURL(blob);$('browser-frame').src=url;if(state.frameUrl)URL.revokeObjectURL(state.frameUrl);state.frameUrl=url;}catch{}finally{state.frameBusy=false;}}
setInterval(()=>{if(active()&&state.view==='workspace'&&!document.hidden)refreshFrame();},250);
async function selectRun(runId){if(state.source)state.source.close();state.runId=runId;state.lastFrame=null;state.eventKey='';$('live-pointer').hidden=true;const snapshot=await api(`/api/runs/${runId}`);renderSnapshot(snapshot);if(active()){const source=new EventSource(`/api/runs/${runId}/events`);state.source=source;source.addEventListener('snapshot',event=>{if(state.runId!==runId)return;const data=JSON.parse(event.data);renderSnapshot(data);if(!active()){source.close();loadRuns().catch(()=>{});}});source.onerror=()=>{if(active())$('feed-status').textContent='Reconnecting…';};}}
$('expand-browser').addEventListener('click',async()=>{const panel=$('browser-panel');if(document.fullscreenElement){await document.exitFullscreen();return;}if(panel.classList.contains('expanded')){panel.classList.remove('expanded');return;}try{await panel.requestFullscreen();}catch{panel.classList.add('expanded');}});
document.addEventListener('keydown',e=>{if(e.key==='Escape')$('browser-panel').classList.remove('expanded');});
async function loadRuns(){const data=await api('/api/runs');state.runs=data.runs;state.currentRunId=data.current_run_id;$('run-count').textContent=data.runs.length;$('history-total').textContent=`${format(data.runs.length)} saved runs`;$('history-body').innerHTML=data.runs.length?data.runs.map(run=>`<tr><td><strong>${esc(run.project_name)}</strong><small>${esc(run.run_id)}</small></td><td>${run.started_at?esc(new Date(run.started_at).toLocaleString()):'—'}</td><td><span class="badge ${run.active?'RUNNING':''}">${esc(run.active?'Running':{browser_llm:'Model agents',browser_fixed:'Fixed regression',browser_random:'Random permitted actions',browser_adaptive:'Local adaptive'}[run.mode]||run.mode)}</span></td><td>${run.report_available?`<span class="history-count">${run.counts.PASS} passed</span><span class="history-count fail">${run.counts.FAIL} failed</span>`:'Report pending'}</td><td><div class="table-actions"><button class="button secondary small" data-open-run="${run.run_id}">Open run</button><button class="button secondary small" data-report-run="${run.run_id}" ${run.report_available?'':'disabled'}>Show Report</button></div></td></tr>`).join(''):'<tr><td colspan="5"><div class="empty-state">Your completed runs will appear here.</div></td></tr>';updateControls();return data;}
$('refresh-runs').addEventListener('click',()=>loadRuns().catch(error=>notify(error.message,true)));
$('history-body').addEventListener('click',async event=>{const open=event.target.closest('[data-open-run]'),report=event.target.closest('[data-report-run]');try{if(open){await selectRun(open.dataset.openRun);showView('workspace');}if(report)await showReport(report.dataset.reportRun);}catch(error){notify(error.message,true);}});
function reportIssue(runId, issue) {
  if (!issue) return '<p>No issue recorded.</p>';
  const details = [title(issue.category), title(issue.code), issue.check_id].filter(Boolean);
  if (issue.elapsed_ms != null) details.push(`${issue.elapsed_ms} ms`);
  if (issue.unmet_conditions?.length) details.push(issue.unmet_conditions.join(', '));
  return `<p>${esc(details.join(' · '))}</p>${evidenceLinks(runId, issue.evidence_refs)}`;
}

function reportCoverage(runId, coverage, checks) {
  if (coverage?.status !== 'mapped') return '<p>No approved requirement mapping for this run.</p>';
  const byId = new Map(checks.map(check => [check.rule_id, check]));
  return coverage.requirements.map(row => {
    const linked = row.check_ids.map(id => {
      const check = byId.get(id);
      return `<li>${esc(id)} · ${esc(title(check?.outcome || 'UNTESTED'))}${evidenceLinks(runId, check?.evidence_refs)}</li>`;
    }).join('');
    return `<details class="report-check"><summary><span>${esc(row.id)} · ${esc(row.expected)}</span>
      <span class="badge ${esc(row.outcome)}">${esc(title(row.outcome))}</span></summary>
      <div class="detail-content">${row.reason ? `<p>${esc(row.reason)}</p>` : ''}${linked ? `<ul>${linked}</ul>` : ''}</div></details>`;
  }).join('');
}

function hasSource(bug) {
  const source = bug.diagnosis?.source;
  return Boolean(source?.file && source.lines?.length);
}

function renderSource(bug, index) {
  const diagnosis = bug.diagnosis;
  const source = diagnosis.source;
  const status = diagnosis.root_cause_status || bug.root_cause_status;
  const label = ['VERIFIED', 'CONFIRMED'].includes(status) ? 'Verified' : 'Suspected';
  const location = source.line ? `${source.file}:${source.line}` : source.file;
  const lines = source.lines.map(row => `<span class="source-row"><span class="source-number">${esc(row.line)}</span><span class="source-text">${esc(row.text)}</span></span>`).join('\n');
  return `<article class="source-card" id="report-source-${index}">
    <div class="source-header"><div><h4>${esc(bug.rule_id)}</h4>
      <code>${esc(location)}</code></div><span class="badge">${label}</span>
      <button type="button" class="button secondary small" data-copy-source>Copy code</button></div>
    <pre tabindex="0" aria-label="Numbered source snippet"><code>${lines}</code></pre>
    ${diagnosis.explanation ? `<p>${esc(diagnosis.explanation)}</p>` : ''}
    ${diagnosis.uncertainty ? `<p>${esc(diagnosis.uncertainty)}</p>` : ''}</article>`;
}

function renderFinding(runId, bug, index) {
  const diagnosis = bug.diagnosis || {};
  const confidence = diagnosis.root_cause_status || bug.root_cause_status;
  const alternatives = (diagnosis.alternative_explanations || []).map(reason => `<li>${esc(reason)}</li>`).join('');
  const replays = (diagnosis.replay || []).map(replay => {
    const outcome = replay.outcome || (replay.reproduced ? 'REPRODUCED' : 'NOT_REPRODUCED');
    const steps = (replay.steps || []).map(step => `<li>${esc(typeof step === 'string' ? step : JSON.stringify(step))}</li>`);
    return `<p>Attempt ${esc(replay.attempt)} · ${esc(title(outcome))}</p>
      ${replay.starting_state ? `<p>${esc(replay.starting_state)}</p>` : ''}
      ${replay.reason ? `<p>${esc(replay.reason)}</p>` : ''}${steps.length ? `<ol>${steps.join('')}</ol>` : ''}`;
  }).join('');
  return `<article class="finding"><h4>${esc(bug.rule_id)}</h4>
    <div class="report-meta"><span>Evidence · ${esc(title(bug.evidence_level || bug.behavioral_status))}</span>
    <span>Independent cause · ${esc(title(bug.independent_cause || 'NOT_ESTABLISHED'))}</span>
    ${confidence ? `<span>Location confidence · ${esc(title(confidence))}</span>` : ''}</div>
    ${diagnosis.explanation ? `<p>${esc(diagnosis.explanation)}</p>` : ''}
    <div class="finding-label">Reproduction${bug.reproduction_outcome ? ` · ${esc(title(bug.reproduction_outcome))}` : ''}</div>
    ${replays || '<p>No replay recorded.</p>'}
    ${hasSource(bug) ? `<p><a href="#report-source-${index}">View source code</a></p>` : ''}
    ${diagnosis.uncertainty ? `<p>${esc(diagnosis.uncertainty)}</p>` : ''}
    ${alternatives ? `<div class="finding-label">Alternative explanations to verify</div><ul>${alternatives}</ul>` : ''}
    ${evidenceLinks(runId, [...new Set([...(bug.evidence_refs || []), ...(diagnosis.evidence_refs || [])])])}</article>`;
}

async function showReport(runId) {
  const data = await api(`/api/runs/${encodeURIComponent(runId)}/report`);
  const report = data.report;
  const checks = report.assertions || [];
  const bugs = report.bug_candidates || [];
  const sources = bugs.map((bug, index) => hasSource(bug) ? renderSource(bug, index) : '').join('');
  const sourceSection = sources || ((bugs.length || checks.some(check => check.outcome === 'FAIL'))
    ? '<p>No source snippet was captured for this run. See Findings for the available diagnosis.</p>' : '');
  $('report-title').textContent = runId;
  $('download-pdf').href = `/api/runs/${encodeURIComponent(runId)}/report.pdf`;
  const sourcePdf = $('download-source-pdf');
  sourcePdf.href = `${$('download-pdf').href}?include_source=true`;
  sourcePdf.hidden = !sources;
  const channel = data.delivery?.channel === 'telegram' ? 'Telegram' : 'Delivery';
  const deliveryLabels = {DISABLED:'Off', NOT_CONFIGURED:'Sender setup required', PENDING:'Preparing delivery',
    ACCEPTED:'Accepted', FAILED:'Failed', UNCONFIRMED:'Unconfirmed'};
  const delivery = deliveryLabels[data.delivery?.status] || 'No delivery requested';
  const totals = ['PASS', 'FAIL', 'BLOCKED', 'INCONCLUSIVE'].map(outcome =>
    `<div class="report-stat"><strong>${checks.filter(check => check.outcome === outcome).length}</strong>
    <span>${title(outcome)}</span></div>`).join('');
  const checkDetails = checks.map(check => `<details class="report-check"><summary>
    <span>${esc(check.rule_id)}</span>
    <span class="badge ${esc(check.outcome)}">${esc(check.outcome)}</span></summary>
    <div class="detail-content"><p>Expected</p><pre>${esc(JSON.stringify(check.expected, null, 2))}</pre>
    <p>Observed</p><pre>${esc(JSON.stringify(check.actual, null, 2))}</pre>
    ${evidenceLinks(runId, check.evidence_refs)}</div></details>`).join('');
  const issues = (report.issues || []).map(issue => `<li>${reportIssue(runId, issue)}</li>`).join('');
  const findings = bugs.map((bug, index) => renderFinding(runId, bug, index)).join('');
  const activity = agents.map(([role, name]) => {
    const info = report.agent_activity?.[role] || {};
    const detail = info.inactivity_reason || (info.model_decisions === undefined
      ? "Decision sources unavailable"
      : `${format(info.accepted_model_decisions)} model choices applied · ${format(info.deterministic_operations)} deterministic operations`);
    return `<div class="report-stat"><strong>${format(info.executed_actions)} tools</strong>
      <span>${esc(name)}</span><span>${esc(detail)}</span></div>`;
  }).join('');
  $('report-content').innerHTML = `
    <div class="report-meta"><span>Execution status · <strong>${esc(title(report.execution_status || 'NOT_RECORDED'))}</strong></span>
    <span>Objective outcome · <strong>${esc(title(report.objective_outcome || 'UNMAPPED'))}</strong></span>
    ${report.app_version ? `<span>Build revision · <strong>${esc(report.app_version)}</strong></span>` : ''}
    ${report.source_commit ? `<span>Source commit · <strong>${esc(report.source_commit)}</strong></span>` : ''}
    ${report.target?.url ? `<span>Target · <strong>${esc(report.target.url)}</strong></span>` : ''}
    <span>Mode · <strong>${esc(title(report.execution_mode || 'NOT_RECORDED'))}</strong></span>
    <span>Cleanup · <strong>${esc(report.cleanup?.outcome || 'Not recorded')}</strong></span>
    <span>${esc(channel)} · <strong>${esc(delivery)}</strong></span></div>
    <div class="report-summary">${totals}</div>
    ${sourceSection ? `<h3>Source code</h3>${sourceSection}` : ''}
    <h3>Requirement coverage</h3>${reportCoverage(runId, report.requirement_coverage, checks)}
    <h3>Execution issues</h3><p><strong>First failure</strong></p>${reportIssue(runId, report.first_failure)}
    <p><strong>Final stopping reason</strong></p><p>${esc(report.stop_reason || 'No stopping reason recorded.')}</p>
    ${report.stopping_issue ? reportIssue(runId, report.stopping_issue) : ''}
    ${issues ? `<details class="report-check"><summary>Issue timeline</summary><ol>${issues}</ol></details>` : ''}
    <h3>Checks &amp; evidence</h3>${checkDetails}<h3>Findings</h3>${findings || '<p>No failing checks recorded.</p>'}
    <h3>Agent activity</h3><div class="report-summary">${activity}</div>
    ${report.agent_reviews?.diagnosis?.conclusion ? `<div class="review">${esc(report.agent_reviews.diagnosis.conclusion)}</div>` : ''}
    <h3>Evidence library</h3>${evidenceLinks(runId, data.evidence)}`;
  if (!$('report-dialog').open) $('report-dialog').showModal();
  $('report-dialog').scrollTop = 0;
}
$('report-content').addEventListener('click', async event => {
  const button = event.target.closest('[data-copy-source]');
  if (!button) return;
  const rows = button.closest('.source-card').querySelectorAll('.source-text');
  try {
    await navigator.clipboard.writeText(Array.from(rows, row => row.textContent).join('\n'));
    button.textContent = 'Copied';
  } catch {
    button.textContent = 'Select code to copy';
    button.closest('.source-card').querySelector('pre').focus();
  }
});
$('show-report').addEventListener('click',()=>showReport(state.runId).catch(error=>notify(error.message,true)));$('close-report').addEventListener('click',()=>$('report-dialog').close());$('report-dialog').addEventListener('click',event=>{if(event.target===$('report-dialog')){const rect=event.target.getBoundingClientRect();if(event.clientX<rect.left||event.clientX>rect.right||event.clientY<rect.top||event.clientY>rect.bottom)event.target.close();}});
async function initialize(){renderAgents(null);try{const data=await api('/api/projects');state.projects=data.projects;state.defaults=data.defaults;state.inherited=data.inherited_secrets;const saved=localStorage.getItem('qa-project');selectProject(state.projects.some(p=>p.id===saved)?saved:state.projects[0]?.id);const runs=await loadRuns();if(runs.current_run_id||runs.runs[0])await selectRun(runs.current_run_id||runs.runs[0].run_id);if(location.pathname==='/browser-workspace')showView('setup');if(!state.projects.length)notify('Create a project to connect your target and start a new run.');}catch(error){notify(error.message,true);}}
initialize();
