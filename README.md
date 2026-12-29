# QA Studio for generic websites

Supply an authorized website URL, test data, permitted actions and expected outcomes. Review the plan before execution.

## Local setup (Windows / PowerShell)

Use Python 3.11 or newer with Git on PATH. Phase A used Python 3.14 on Windows. From this repository:

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python -m pip install -e . --no-deps
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $PWD '.local\browsers'
.\.venv\Scripts\python -m playwright install chromium --no-shell
.\.venv\Scripts\python -m qa_poc.cli doctor
```

Set GROQ_API_KEY in the ignored .env for model use. For optional integration fixtures run `python scripts/local_postgres.py setup` before editing .env.

## Browser-only observation

Use `qa-poc observe` with a target URL, objective and expected title to check a page using real Chromium. This command uses workspace files for state and requires no account or database. See the [Phase B progress document](docs/phase-b-progress.md) for the command and shared interfaces.

## Reviewed browser workflows

Use `plan-browser` to turn a request into a reviewable plan. Inspect the plan, and execute it with `run-browser --approve` only on a controlled test target. Drafting and model execution require a model key. Imported plans also support `--mode adaptive`, `--mode random --seed 7` and `--mode fixed --fixed actions.json` without a key. The browser runner uses the plan's approved actions and test data aliases, and isolated sessions for supplied test accounts. See [Phase C progress](docs/phase-c-progress.md) for the request format, commands and verification.

## Cross-layer verification

Add `--verification` to a reviewed browser run to configure API and PostgreSQL checks, fresh-context replay, matching-source evidence and run-owned data cleanup. See [Phase D progress](docs/phase-d-progress.md) for the profile shape, fixture results and limits.

## External website benchmark and result interpretation

The [testing benchmark](testing-benchmark/README.md) includes reviewed workflows for independent open-source applications. Start with Gitea for cross-layer consistency, then try BookStack or Linkding for authentication and navigation. Deploy the pinned versions locally, seed the listed fixtures, and configure only the account and read-only connection references required by the chosen case.

When evaluating a run, record the execution mode, application version, model selection, per-check verdicts, evidence references, cleanup status, and elapsed time. Keep blocked or inconclusive checks in the results so that unavailable credentials, provider quotas, and browser compatibility issues are visible.

- A browser observation can establish visible behavior. An approved API or database check provides separate evidence about the underlying state.
- A completed fixed or scripted run validates tool execution. Live specialist cooperation is established by linking actual model decisions to tool actions and shared evidence.
- A successful replay supports reproducibility. A likely source location still requires supporting source reads and matching build information.

See the benchmark's [scenario index](testing-benchmark/test-scenarios.csv) and [scoring sheet](testing-benchmark/scoring.csv) to prepare a comparable run and record its results.

## Dashboard browser workflow and evaluation pilot

In QA Studio, choose **Project settings** to save a target, objective, account references and optional verification. Draft or import a plan, save the project and review the plan before using **Start run** in the Run workspace. The shared **Live browser** panel shows the active Chromium session and a cursor that follows the agent's pointer actions. Editable fields are masked in the generic preview. See [Phase E progress](docs/phase-e-progress.md) for the pilot results and remaining benchmark work.

## Tests

```powershell
.\.venv\Scripts\python -m pytest -q
$env:QA_INTEGRATION = '1'
.\.venv\Scripts\python -m pytest -q
```

Integration tests require the local cluster and installed Chromium. They exercise clean/seeded builds, actual cross-specialist record sharing, source grounding, exact assertion outcomes, secret-free artifacts, read-only verifier enforcement and removal of run-owned rows. They do not call a model. Integration artifacts use a workspace-local test directory.

CLI exit 2 means setup, configuration or incomplete verification requires attention. An observed application defect is represented in the report rather than mistaken for a runner error.

The implementation follows the framework APIs documented in [LangChain models](https://docs.langchain.com/oss/python/langchain/models) and [LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api). The local PostgreSQL helper uses the [Zonky test-binary distribution](https://github.com/zonkyio/embedded-postgres-binaries).

## Web dashboard

```powershell
.\.venv\Scripts\python -m qa_poc.cli dashboard
```

Open **http://127.0.0.1:8080** for saved project configurations, secure credential settings, Start/Stop controls, agent activity, an expandable live browser, and reports with evidence and source findings.
