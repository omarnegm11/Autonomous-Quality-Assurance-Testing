# Validation report

Offline input validation passed for **10 website records, 11 workflow requests, 11 proposed plans, 4 verification profiles, 4 credential maps, and 11 scoring rows**.

## Checks completed

- Resolved all ten release tags or source revisions to Git commits and checked their upstream license files. The site index contains the pinned source, license and install links. TodoMVC's upstream license file identifies MIT as the default.
- Loaded requests, plans and verification profiles with the project's Pydantic models. Checked that each plan contains its matching request and that combined assertion dependencies resolve through the project's test plan model.
- Checked all case file references, coverage and scoring IDs, local targets, credential aliases, and environment variable names. Each clean case uses the URL in its website row.
- Reviewed the deep cases against the repository GET routes and upstream repository models. They compare a seeded description using the UI, JSON response and the PostgreSQL repository table. [Gitea API](https://docs.gitea.com/api/1.22/operations/repo-get/) · [Gitea model](https://github.com/go-gitea/gitea/blob/v1.24.6/models/repo/repo.go) · [Gogs API routes](https://github.com/gogs/gogs/blob/v0.14.4/internal/route/api/v1/api.go) · [Gogs model](https://github.com/gogs/gogs/blob/v0.14.4/internal/database/repo.go)
- Checked the pinned static entry points, selected assertion text and relevant dependency manifests. The 2048 clean and changed cases use identical checks and a page-title readiness gate independent of the changed label.

## Live status

All cases are **NOT_RUN**. Application startup, the seeded states, login behavior, container configuration, database grants, actual assertions, replay results and model performance await live execution. Schema validation requires no browser installation or model credentials.

The two deep cases use similar Git hosting workflows. This keeps the comparison controlled and limits the range of backends measured. The authenticated cases rely on the specified seed and landing pages. The proposed plans should be reviewed against those local pages before execution.

The generic runner reports configured API, PostgreSQL and diagnosis checks. Source-based diagnosis and generic business-record cleanup have no profiles in this dataset. The external scenarios leave business data untouched during the workflow, and the setup instructions provide reset steps for the seeded instances.

Run `python -m testing-benchmark.validate` from the project root to repeat the offline input checks.
