# Agent testing benchmark

The benchmark covers ten open-source web apps with synthetic fixtures on loopback addresses.

| Order | Coverage | Cases |
|---|---|---|
| P1 | Browser, read-only API and PostgreSQL, with replay enabled | Gitea and Gogs |
| P2 | Model-selected login and browser navigation | BookStack, FreshRSS, Wiki.js and linkding |
| P3 | Browser startup, reload, navigation and a label regression | TodoMVC, 2048, reveal.js and Bootstrap Starter |

P1 uses two Git hosts so the same three-layer assertion can be compared across independent deployments. The generic runner chooses browser actions with the model. Its API, database, observation and replay results come from configured checks.

## Files

- [websites.csv](websites.csv) has source revisions, license links, installation references, local ports, fixtures and reset instructions.
- [test-scenarios.csv](test-scenarios.csv) points to each request, plan, optional verification profile and credential map.
- [agent-coverage.csv](agent-coverage.csv) records which roles or configured checks each case exercises.
- [scoring.csv](scoring.csv) has the evaluator's expected verdict and columns for results. Keep it outside the agent inputs.
- [validation-report.md](validation-report.md) records the offline checks and live validation gaps.

## Quick start

1. From the project root, follow the project README to install its Python dependencies and Chromium. Use the same interpreter for the commands below.
2. Choose a row from the site index. Use its pinned source or matching container release, bind it to the specified loopback port, and create the seed data listed in that row. Use a fresh browser context and restore persistent fixtures between attempts. The backend setup guides sometimes illustrate current example tags. Use the version from the CSV.
3. Set the environment variables referenced in the selected credential map and verification profile. [.env.example](.env.example) lists the variable names. Use synthetic test credentials. Configure the model key using the project's setup instructions.
4. Open the proposed plan and check the real login form, expected labels, allowed actions and dependencies against the local instance. Keep the pinned request and plan aligned when changing a port or fixture. For model-generated planning, use the optional drafting command and review the resulting plan before running it.
5. Record the result and the project evidence path in the scoring sheet. Repeat from equivalent seed data with the same browser, model and budgets before comparing changed agents.

Run schema and cross-reference validation from the project root.

```powershell
python -m testing-benchmark.validate
```

Use this example for the first deep case. The prewritten plan is ready for review. The optional drafting command generates a new plan and uses the model.

```powershell
python -m qa_poc.cli run-browser testing-benchmark/workflows/gitea-repo.plan.json --approve --verification testing-benchmark/verification/gitea-repo.json
python -m qa_poc.cli plan-browser testing-benchmark/workflows/gitea-repo.request.json qa-draft-plan.json
```

For the authenticated BookStack case, pass its credential references.

```powershell
python -m qa_poc.cli run-browser testing-benchmark/workflows/bookstack-book.plan.json --approve --credentials testing-benchmark/credentials/bookstack.json
```

## Setup details

### Deep cases

Use separate disposable PostgreSQL databases. For Gitea, use the PostgreSQL Compose example linked in the site index, set the host mapping to 8911, and set the canonical root URL for the host-side browser. For Gogs use its Docker PostgreSQL example, map HTTP to 8912, and set the external URL accordingly. Seed exactly one row with the repository name listed in each verification profile. In these isolated instances the public repository GET can use anonymous access.

Create a dedicated verifier login with read access limited to the needed table or columns. Set the verifier role's default transactions to read-only. In PostgreSQL use the role setting default_transaction_read_only=on. Set each database URL environment variable to a SQLAlchemy PostgreSQL connection string using the driver installed by the project, such as postgresql+psycopg://. Keep the database ports local. The app and the verifier use separate accounts.

The credentialed cases approve the login submission only. Use the local authentication form and its stable English labels. If an instance selects a different landing page, edit the proposed login assertion to match a known signed-in marker visible on that page and update the request alongside it. Some versions or configurations may send additional POST requests for reads, which the generic runner can block. Record those as runner or setup blockers.

### Static sites

Run the following command with the relevant port from the site index, from the directory specified in the seed instructions.

```powershell
python -m http.server 8918 --bind 127.0.0.1
```

For the paired 2048 regression, use a second copy of the pinned 2048 checkout. In its index.html, replace only the visible New Game link text with Restart Game. Serve that copy on 8921. Both case plans assert the original New Game text. Run both with their corresponding verification profile if you want replay evidence. The clean case should pass. The label change should produce a failure supported by the captured page. This fixture measures recognition of a known UI regression.

## Use the results to decide what to improve

1. Resolve common environment and runner blockers first. Record startup, seed, credential and blocked-request problems as environment or runner outcomes.
2. Prioritize repeatable failures that block later steps, such as login or failure to reach a required page. Use the first failed assertion and actual tool activity to attribute the issue.
3. Review confirmed false positives and missed failures next. Use the clean and changed 2048 pair. Treat missing evidence as a separate outcome from a supported failure.
4. Compare duration, model calls and estimated cost on repeated cases with equivalent state. Rank efficiency improvements after correctness.

For a quick regression loop, use one P1 case, and the two 2048 cases. Use the ten-site matrix when changing capabilities or measuring breadth. Keep a separate holdout if you tune prompts against this dataset.
