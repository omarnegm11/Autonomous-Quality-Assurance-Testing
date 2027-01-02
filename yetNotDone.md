# Outstanding problems and university requirements

## 2 January 2027 native matched benchmark

The 66-slot matrix covered ten pinned applications and the changed 2048 build with two repetitions each for fixed, seeded random and Groq `openai/gpt-oss-120b`. The applications ran on loopback. Each trial used a fresh Chromium context and the same action, time and token limits. Native services shared their seeded databases between trials.

| Strategy | Verified clean workflows | Conclusive assertions | 2048 replays confirmed | Provider stops |
|---|---:|---:|---:|---:|
| Fixed | 20/20 | 44/44 | 2/2 | 0 |
| Random | 12/20 | 28/44 | 2/2 | 0 |
| Groq | 15/20 | 36/44 | 2/2 | 4 |

- The rollup uses all 18 rerun slots for Gogs, Wiki.js and reveal.js. The rerun corrected Gogs repository initialization metadata, matched Wiki.js controls to the deployed English labels, and increased the reveal.js static server connection queue. Original trial records are retained. `provenance.csv` identifies the source of every row in the final `trials.csv`.
- Groq stopped on three tool-generation errors and one rate limit. The decision trace recorded 43 supported and six unsupported model rationales across 49 browser proposals with provider call IDs. The separate live follow-up fixture verified supported rationales for API checkpoints, optional reads, cross-layer comparisons and replay ordering.
- Every strategy reproduced the changed 2048 label in both repetitions. Verified source localization, full deployment resets and matched learning comparisons remain open.

### Core accuracy across labeled fixture builds

`python -m scripts.core_accuracy <output-dir> --repeat 2` runs the fixed strategy against clean, faulted and restored versions of four loopback fixtures. Each trial starts a fresh deployment and Chromium context. The persistence fixture also starts with an empty SQLite table. The evaluator checks exact failure signatures independently of the reviewed plan and records per-build results and evidence paths in `results.json`.

| Fixture | Seeded behavior | Fault checks detected | Reviewed locations matched | Read-only replays confirmed | Clean and restored false reports |
|---|---|---:|---:|---:|---:|
| Catalog UI | Wrong heading | 2/2 | 2/2 | 2/2 | 0/4 |
| Inventory API | Wrong quantity | 2/2 | 2/2 | 2/2 | 0/4 |
| Dispatch persistence | Save acknowledgment followed by missing receipt and API record | 4/4 | 2/2 | 2/2 | 0/4 |
| Member authorization | Authorized fixture account incorrectly receives HTTP 403 | 2/2 | 2/2 | 2/2 | 0/4 |

- All 24 trial workflows verified their expected verdicts, with 48/48 conclusive checks. The persistence workflow offered two independent fault checks per repetition, and the evaluator independently checked SQLite. Its two receipt replays remained inconclusive because replay would repeat the write. The API read reproduced the missing record in both trials.
- All eight reviewed hints matched the labeled configuration line and deployment revision. The restored builds passed all checks. Cause confidence remains limited to these controlled, single-setting mutations. The matrix measures fixed-runner correctness and reviewed-hint verification. Broader autonomous localization and resets across the external catalog remain unverified.

### Decision-strategy audit

- Three accepted submissions used the input-entry rationale. These were FreshRSS repetition 1 and both Wiki.js repetitions. Their login assertions passed independently.
- In Linkding repetition 2, an accepted menu click was described as the required tag action. Two later check proposals were rejected because the reviewed readiness conditions were still pending. The bookmark assertion stayed inconclusive, with no defect attributed to it.
- Local regressions cover both rationale errors and a premature check. Labeled browser fixtures distinguish a missing click, missing reload and missing observation from a clean result and an observed mismatch. The mismatch produces a finding with an unconfirmed cause.

### TodoMVC workflow-set regression

- `v1` runs the fixed shell workflow and verifies the document title and `todos` heading after a reload. `v2` adds the task lifecycle and then runs the same shell workflow with the same plan and actions.
- The lifecycle verifies the rendered titles and completed-item count after creating, completing and clearing a task. It then creates a second task and verifies that reloading clears the pinned ES5 build's in-memory state. Each workflow starts in a fresh browser context.
- Two repetitions on TodoMVC `ff43b02e59dfa604386bb382034b2cd07c2bcd8a` with Chromium `159.0.8154.6`, `en-US` and headless mode produced six passing trials and 16 passing checks. The shell passed in both sets and recorded the required reload on all four attempts.
- `python -m scripts.todomvc_regression <output-dir> --source-root <pinned-es5-dir> --repeat 2` records the workflow set and repetition, pinned source hashes, shell plan hash, fixed actions and browser settings. Each shell run links its assertion report. Lifecycle runs retain expected and observed state plus separate screenshots for each repetition.

### Dashboard project and developer report

- A local Chromium regression imported a reviewed plan with a build verification profile, entered synthetic account references, saved the project and required explicit approval before running. The member sign-in passed and the report omitted the account values.
- The public status check expected `Service available` and observed `Service delayed`. A fresh browser replay reproduced the mismatch by opening the reviewed target and clicking **Service status**. The dashboard showed the expected and observed values, replay steps, downloadable evidence, the verified build `library-fixture-r2`, and `status.html:2` with likely location confidence.
- The report lists runtime data or configuration and another rendering path as alternative explanations to verify. The replay established the behavior and the manifest verified the deployed revision. Independent cause remains open under Core accuracy.

### Linkding post-save reconciliation

- `scripts/linkding_persistence.py` ran two clean and two injected-loss trials on pinned Linkding `24b5ad6cc9bde497b5d1b1e86aed5a2fb7d25c2f`, with a fresh SQLite snapshot and Chromium context per trial. Each trial signed in as a synthetic account, created a bookmark through the API, and confirmed that the returned ID was present in the rendered UI, API response and database before the test reload.
- The post-reload observation determined the next action. The evaluator opened the retained bookmark in 2/2 clean trials. In both injected-loss trials, the UI row disappeared, the API returned 404 for the same ID and a read-only SQLite query found no row. The evaluator reconciled that missing record after the first save. All four trials preserved the unrelated bookmark.
- The experiment uses deterministic branching and simulates loss by deleting only the newly created row from the disposable fixture after the successful save. The result records the elected action, evidence for all three layers, and screenshots before and after reload.

### Replay consistency and source attribution

- A reviewed verification profile can set `replay_failures: true` and `replay_attempts: 2` or `3`. The default remains one attempt. Each browser replay starts in fresh contexts, and each attempt retains its own observation and evidence. A reproduced mismatch followed by a different conclusive result is reported as `INCONSISTENT` in the finding and dashboard.
- Two Chromium fixture variants each produced one reproduced mismatch and one non-reproduction. With a matching deployment revision, the report retained the reviewed hint `status.html:1` and left cause unconfirmed. With a mismatched revision, the report omitted the source location. Incorrect attributions were 0/1 for the matched hint and 0/1 for the rejected mismatched hint. These are fixture checks. Broader localization accuracy is tracked under Core accuracy.
- Existing isolated Linkding trials cover expired sessions and preservation of unrelated records. The Chromium and PostgreSQL regressions cover interrupted writes, read-only verification, cross-layer evidence and scoped cleanup.

### Cross-layer handoff and reset

- The Catalog and Dispatch fixtures each create a record and show its ID in the browser receipt. The shared run state retains the verified run-owned ID. API and read-only PostgreSQL evidence record the same ID and independently check the returned record and its business value.
- The runner records when it reserves and releases a browser session for an action. Tests verify balanced entries after successful actions and release after an interrupted write. The decision trace identifies the API and database checks as configured deterministic operations. Live follow-up choices remain attributed to the model when used.
- Both fixtures replay the public status mismatch in a fresh browser context and verify the deployed source manifest. A fresh fixture table and restored status response pass the targeted browser check. Both write trials remove only the created record and preserve the unrelated record. The reset applies to these fixtures. Whole-catalog deployment reset evidence remains outside this demonstration.

### Matched history, prompt and ranking comparisons

`python -m scripts.decision_comparison <output-dir> --repeat 2` ran 20 trials on 2 January 2027. Each arm used two clean and two changed builds of the local records fixture in fresh Chromium contexts. The model reference used Groq `qwen/qwen3.8-27b`, the specialist layout, the standard prompt, and history off. The history arm enabled history only. The prompt arm kept history off and added a sentence about the reviewed reload. The local ranking arm removed only the goal-word overlap score. Each treatment compares with its reference from the same session.

| Treatment | Correct verdicts | Conclusive verdicts | Provider stops | Total time change | Action change | Model token change |
|---|---:|---:|---:|---:|---:|---:|
| History on | 4/4 (+0) | 4/4 (+0) | 0/4 (+0) | +32.47 s | +0 | +40 |
| Reload prompt | 4/4 (+0) | 4/4 (+0) | 0/4 (+0) | +43.37 s | +0 | +136 |
| Ranking without goal-word overlap | 0/4 (-4) | 0/4 (-4) | 0/4 (+0) | +0.11 s | +12 | +0 |

The model reference had four correct verdicts, 12 actions and 8,104 tokens. The local ranking reference had four correct verdicts, 12 actions and zero tokens. With the overlap score disabled, the adaptive chooser visited Help first and all four runs ended inconclusive. Provider retries affected live timings. The fixture shows a ranking effect and no observed accuracy gain from the history or prompt changes. The results do not establish a whole-catalog improvement. `comparison.json` retains every trial, sample sizes, metric totals, reference values and deltas.

## Authorization and expired-session follow-up

The next core-accuracy and robustness checks now have executable evidence in `scripts/linkding_authorization.py`. Two repetitions each of clean, injected ownership failure, and restored behavior passed all six evaluator trials on the pinned Linkding application.

- Owner reads succeeded in 6/6 attempts. The unrelated account was blocked in 4/4 clean/restored attempts.
- The evaluator detected and repeated both injected ownership failures. Restoring the filter blocked access in 6/6 attempts.
- Expired server sessions returned HTTP 401 in 6/6 attempts. Scoped cleanup preserved the unrelated record in 6/6 attempts.
- Each attempt used a new migrated database. The injection location at `bookmarks/api/routes.py` line 72 is evaluator-known. Automatic localization remains unverified for this fault.

See the [authorization report](../outputs/linkding-authorization-review.md) and [evidence archive](../outputs/linkding-authorization-evidence.zip). These supplemental application request tests preceded the matched fixture matrix above. Full deployment resets across the external catalog remain unverified.

## 30 December 2026 follow-up

The rerun covered all ten catalog sites and the changed 2048 build. In the 66-slot reference matrix, fixed verified 19/20 clean workflows, random verified 12/20, and Groq 120B verified 4/20 with 16 provider-stopped attempts. A separate 22-slot Groq 20B follow-up verified 19/20 clean workflows with no provider-stopped attempts. All attempts are retained. See the [comparison and evidence index](../outputs/ten-site-review.md).

- Successful action traces now gate reloads, navigation, and ordered login inputs. The fixed baseline passed both repetitions on BookStack, FreshRSS, Wiki.js, and linkding. Wiki.js can issue the exact reviewed GraphQL reads needed by the fixture.
- The 2048 replay compares the affected control instead of the random tile values. The runner reports a likely, deployment-bound location. An independent clean, changed, and clean check verified the served source and confirmed index.html line 31.
- The supplemental Gitea API fault produced the expected disagreement between the browser, API, and PostgreSQL in all three comparator strategies. The versioned TodoMVC extension covered the original workflow and the added lifecycle.
- A separate Linkding evaluator followed the same bookmark ID through the UI, API, and SQLite on four fresh snapshots. Both injected post-save losses were confirmed after reload, and all four trials preserved the unrelated bookmark after scoped cleanup. This evaluator used a deterministic reconciliation decision.
- The history-on and history-off cohorts used the same prompt and action rules. Provider stops in the history-off cohort limit what the difference establishes. Isolated prompt and ranking experiments, full backend reset across the ten-site matrix, and the contributor demos remain open.

The figures and observations below describe the 29 December baseline. The checklist remains the submission review record.

## 29 December 2026 baseline

**Submission status — incomplete.** Fixed regression verified 10 of 20 clean workflows. Groq verified 8 of 20 and produced conclusive results for 10 fewer assertions. Both detected the same seeded fault twice. Neither automatically located the cause.

The university rubric asks for a fair comparison. It sets no minimum win rate against fixed tests. The most important gaps are unreliable workflow verification, limited fault diversity, missing automatic localization and insufficient evidence of learning.

## Evidence and scope

The 29 December 2026 UTC experiment used the ten local deployments in the [website catalog](testing-benchmark/websites.csv). The tested working tree included local changes beyond commit `4d75e5c`. That commit alone cannot reproduce these results.

- **66 primary trials** covered 10 clean cases and one changed 2048 build, with three strategies and two repetitions per case. All attempts count, including failures. No best-run filtering was used.
- Each trial had a fresh Chromium context and ceilings of 24 action units, 120 seconds and 20,000 model tokens. Random seeds were 11 and 12. Groq used `openai/gpt-oss-120b` with low reasoning effort.
- The 17 diagnostic trials and separate independent browser checks are excluded from the main comparison. Persistent services were shared. Full database and session snapshot restoration was not verified.
- The experiment outputs are `ten-site-trials.csv`, `ten-site-summary.csv`, `ten-site-evidence.zip` and `ten-site-review.md`. They are separate from this issue list. The archive maps trial IDs to evidence under `runs/<run_id>.json`.

| Measure | Fixed | Random | Groq |
|---|---:|---:|---:|
| Clean trials passing assertions | 10/20 | 10/20 | 10/20 |
| Clean workflows passing with required actions recorded | 10/20 | 8/20 | 8/20 |
| Sites verified in both clean repetitions | 5/10 | 4/10 | 3/10 |
| Conclusive assertions | 34/44 | 33/44 | 24/44 |
| Seeded fault reproduced | 2/2 | 2/2 | 2/2 |
| Seeded fault correctly localized by the system | 0/2 | 0/2 | 0/2 |
| Confirmed replays / candidate reports | 2/11 | 2/11 | 2/3 |
| Confirmed replays / attempted replays | 2/2 | 2/2 | 2/2 |
| Candidate reports per designated clean run | 0.45 | 0.45 | 0.05 |
| Mean distinct observed states per run | 1.27 | 1.50 | 1.27 |
| Browser actions per confirmed occurrence | 30.5 | 43 | 20 |
| Mean seconds per attempt | 17.1 | 16.5 | 19.3 |
| Attempts stopped by provider limits | 0/22 | 0/22 | 7/22 |

A state is a distinct combination of URL path, title and visible text within a run. The action ratio divides all browser actions by two confirmations of one fault. Clean-build candidates count as false reports for scoring. Seven Groq trials stopped early, including three without a model decision. Fewer reports and actions alone do not establish better precision or efficiency.

## Observed problems to fix

| Problem | Evidence | Acceptance check |
|---|---|---|
| A required action can be skipped | Random and Groq passed TodoMVC text checks without reloading. A later linkding trial passed without a tag click. | Require successful action evidence in the correct step and session before crediting the workflow. Add tests that deliberately skip each action. |
| Login and navigation are unreliable | None of the three strategies completed BookStack, FreshRSS, Wiki.js or linkding in the primary trials. Independent browser checks reached all four targets. Duplicate labels, incomplete navigation and uncertain submissions affected the runner. | Match controls by role, form and current state. Verify signed-in state and destination after each transition. Reconcile uncertain submissions before retrying. |
| Background requests can block a workflow | Wiki.js showed a network error when the runner blocked background POST requests. | Identify the exact required reads and test a narrowly reviewed permission for them. Keep unapproved operations blocked. |
| Early observations can produce false reports | Some reveal.js runs checked an empty slide. A nonempty-text gate produced six inconclusive follow-ups. | Wait for a stable slide and enabled navigation control within budget. Record an unmet readiness condition separately from an incorrect heading. |
| Provider limits distort comparison | Groq stopped in 7 of 22 attempts. | Record provider errors separately, bound retry time, reserve sufficient capacity and repeat the full matched comparison. Preserve original failures. |
| Reproduction is stronger than localization | All six changed-build trials reproduced the 2048 label mismatch. An independent clean/changed/clean check traced it to `index.html` line 31. No strategy proposed that location. | Verify the deployed revision, inspect matching source read-only and run a targeted test that would disprove the proposed cause. Score automatic attribution separately from evaluator findings. |

## University requirements still open

Partial means some evidence exists, but the full requirement has not been demonstrated. Items below describe the remaining evidence or implementation work.

- Browser decision traces now record the reason when the runner rejects a proposal during reviewed-action validation. The accepted model-decision count excludes those proposals.
- All eleven catalog plans now map their expected outcomes to reviewed checks. The Gitea and Gogs repository description requirements use browser, API and database evidence. Offline benchmark validation checks that every outcome and assertion is covered.
- Run reports link to `specialist_decisions.jsonl`. Browser decisions record why an observation gate or submission precondition withheld an operation, and link satisfied ordered prerequisites to their successful action IDs. The adaptive chooser records the total number of candidates and the top 20 scores with their reasons and observation control references. Local Chromium fixtures cover ranking, unmet gates, ordered login inputs and repeat-submission blocking.
- Live browser decisions record the model's structured reason, whether the current evidence supports it, and the observed comparison for checks. Groq trials with `qwen/qwen3.8-27b` passed the gated reload and synthetic login workflows. The clean and changed 2048 fixtures reported the expected pass and mismatch, with supported reasons in the final paired run. An earlier changed-fixture run flagged an incorrect model reason as unsupported and still reported the mismatch.
- API and diagnosis follow-ups now record the model's reason alongside the reviewed option and evidence references. The runner checks whether the selected option supports that reason. A live Groq fixture verified checkpoint ordering, a bounded optional API read, cross-layer comparison and replay ordering. The local regression suite also covers unsupported reasons and selections outside the approved options.

- [x] **Core accuracy.** Verified the fixed runner on 24 matched UI, API, persistence and authorization fixture trials, with exact fault signatures, per-build scores, replay evidence and verified source hints.
- [x] **Decision strategy.** Reviewed all six unsupported model rationales and expanded regression coverage for incomplete execution, unavailable evidence and mismatches with an unconfirmed cause.
- [x] **Dynamic adjustments.** Verified observation-driven branching on pinned Linkding and reconciled the same bookmark ID across UI, API and database in two clean and two fresh injected-loss trials.
- [x] **Continuous improvement.** Ran isolated history, prompt and ranking comparisons with dated matched references and retained all 20 trials. The ranking change affected this fixture. History and prompt changes tied their reference on accuracy.
- [x] **User interaction.** Verified the saved-project setup, approval, synthetic sign-in and developer report end to end in Chromium.
- [x] **Integration and agent communication.** Verified the shared record ID, action lifecycle, fresh fixture reset, independent replay, deployed-source binding and targeted confirmation on the Catalog and Dispatch applications.
- [x] **Scalability.** Versioned the TodoMVC workflow sets, documented checks, state and reporting, and passed two matched repetitions of each set on the pinned revision.
- [x] **Robustness and invalid input.** Verified failure replay disagreement and source attribution on labeled fixture builds, with existing coverage for expired sessions, write interruptions and scoped cleanup. Broader cross-application attribution remains under Core accuracy.

### Deferred university deliverables

These were previously deferred and have not been assessed as complete.

- [ ] **Presentation.** Each contributor should explain their work, demonstrate an independent replay, explain what would rule out the proposed cause and answer questions using the complete trial table.
- [ ] **Documentation.** Record design, setup, limitations, individual contributions, exact runner and target revisions, expected outcomes, replay logs and confirmed locations. Publish a reproducible results table with sources, all trials, failures, baseline changes and an explicit best-trial selection rule.

## Suggested order

1. Enforce action evidence and repair the four login workflows and slide readiness checks.
2. Verify reset and cleanup, then add labeled faults with independently known source locations.
3. Run the matched strategy and learning comparisons with stable provider capacity.
4. Reconcile all reports against the labels and complete the deferred submission material.
