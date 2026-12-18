# Working on Liner Notes (for AI agents and people)

Liner Notes is a Spotify listening-stats site: FastAPI + SQLAlchemy backend (`backend/`), vanilla JS + Chart.js
frontend (`frontend/`), Alembic migrations, SQLite locally and Postgres in production on Render.

Several agents often work at once, unattended, overnight. These rules exist so that in the morning every PR is
either green and reviewable or clearly explains what it needs. **Read this whole file before your first change.**

## The rules

1. **One issue, one branch, one PR.** Keep it small. Link the issue in the description (`Fixes #N`).
   Don't fold unrelated cleanups in: they collide with other agents' work.
2. **One agent per PR.** Never push to a branch or PR another agent (or person) opened. If you need something
   changed there, comment on the PR or the issue instead.
3. **Every fix or feature comes with a test** that fails without your change. CI enforces it
   (`scripts/pr_rules.py`). Only a human may add the `no-test-needed` label.
4. **Never skip, xfail, weaken or delete a test to get green.** Fix the cause. CI fails PRs that add
   `skip`/`xfail` or remove tests; only a human may add `test-change-approved`.
5. **Never merge.** Not your own PR, not anyone's. Ethan reviews and merges. Never push to `main`
   (`docs/agents/branch-protection.md` describes how `main` is protected).
6. **Never call a PR done while CI is red.** Read the failing job's log, fix it, push again. If you're stuck
   after two honest attempts, say so plainly in the PR description, with the error.
7. **`main` deploys itself to production** (Render) once CI passes, then a smoke test runs against the live site.
   So anything that merges is live minutes later: no "temporary" hacks, no debug output, no secrets.
8. **No secrets in the repo**, logs, test fixtures or PR text. Real keys live in Render and GitHub settings.
   Tests never touch the network (`tests/conftest.py` blocks it); mock external APIs.
9. **Both databases.** Code must work on SQLite and Postgres. CI runs the suite on both.
10. **Don't touch** `requirements*.txt` by hand (edit the `.in` file, then `make lock`), `frontend/vendor/`
    (pinned, hash-checked), or `.github/workflows/` unless the issue is about CI.

## Setup and commands

Python **3.12 exactly** (`.python-version`): the dev tools (pgserver) have no 3.13 wheel. Node 24 for the JS tests.

```bash
make setup           # venv + locked deps + demo data (first time)
make ready           # RUN BEFORE EVERY PUSH: lint, security lint, migration chain, PR rules, tests, coverage
make test            # SQLite suite + frontend JS tests (node --test)
make test-postgres   # same suite on a throwaway local Postgres (pgserver, no Docker)
make e2e             # Chromium browser tests (first: scripts/make_sample_export.py; see below)
make stress          # load and concurrency against a 3-worker server
make next-migration  # the revision id to give a new migration
```

Run one file or test while iterating: `.venv/bin/python -m pytest -q tests/test_uploads.py -k merge`.
After a failure, re-run only what failed while fixing it; run the full suite once at the end.

Browser tests in a sandbox where `playwright install` is blocked: point Playwright at an already-installed
Chromium (e.g. `executable_path` under `/opt/pw-browsers/`), locally only. Never commit that path.

## What CI checks (all must pass)

| Job | What fails it |
|---|---|
| Lint, static analysis, dependency audit | ruff, bandit, pip-audit, locks out of step with `.in` files, **migration chain** |
| Tests (sqlite), Tests (postgres) | any test; **coverage below the floor** (`fail_under` in `pyproject.toml`); **under 80% of the lines your PR changes covered** (diff-cover, SQLite job); stress tests |
| Browser tests | Playwright e2e in Chromium: console errors, CSP violations, 5xx, dialogs |
| Container image | Docker build and locked-down smoke run |
| PR rules | app change without a test, added skip/xfail, deleted tests |
| CodeQL | security findings |

## Database migrations (the most common overnight collision)

Migrations live in `backend/migrations/versions/` as `NNNN_description.py`, in **one straight line**:
each `down_revision` is the previous number. Two PRs that both add `0009` each pass alone, then break `main` once
both merge. So:

- Get the id from `make next-migration`. Set `revision = "NNNN"` and `down_revision` = the previous one.
- Migrations are self-contained: never import app code into them.
- Test the upgrade on both databases (see `tests/test_migrations.py`).
- If `scripts/check_migrations.py` says `main` moved on: merge `origin/main` into your branch, rename your file to the
  next free number, update `revision` and `down_revision`, re-run the tests, push.

## Conflicts and keeping up to date

- Before pushing, `git fetch origin main` and merge it into your branch (`git merge origin/main`). This repo uses
  merge commits; don't rebase or force-push a branch that already has a PR.
- On a conflict, keep both sides' intent. If you can't tell what the other change wanted, read its PR, and ask on
  your PR rather than guessing.
- After merging main in, run `make ready` again.

## Writing code here

- Match the existing style: plain, explanatory comments that say *why*; module docstrings describe the design.
- Every API route is scoped to the caller's session profile (`current_profile` / `writable_profile`); never take
  a profile id from the request. `tests/test_authz.py` checks every route.
- Uploaded files and anything from Spotify, Last.fm or an LLM is untrusted: type-check, `validation.clean_text`,
  bound sizes, and escape on the page (`esc()` / `md()` in `frontend/lib.js`).
- The free Render box has 512 MB of RAM: bound memory in anything that reads uploads or loops over plays.
- Datetimes are naive UTC (`db.utcnow`).
- Update `README.md` when behaviour a user sees changes.

## Which specialist?

Area guides with key files, pitfalls and the tests to run live in [`.claude/agents/`](.claude/agents/), and
[`docs/agents/README.md`](docs/agents/README.md) says which one to assign for a task. Claude Code loads them as
subagents; any other agent should read the matching file before starting.

## Writing the PR

Fill in the template (`.github/pull_request_template.md`). Say what changed, why, how you tested it, and anything
the reviewer must do (a new environment variable, a migration, a Render setting). Keep it short and true: if a
check is red or something is unfinished, say so at the top.
