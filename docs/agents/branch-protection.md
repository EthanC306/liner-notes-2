# Protecting `main` (a one-time setting Ethan turns on)

GitHub settings can't live in the repo, so this is the recommended setup, ready to apply. With it, nothing
reaches `main` (and so production) without a pull request whose checks all passed **against the latest main**.

## What it does, and why each part matters for parallel agents

| Setting | Why |
|---|---|
| Require a pull request | No agent can push straight to `main`. |
| Required checks: lint, both test jobs, browser, container, PR rules | A red PR can't be merged, even by accident. |
| **Require branches to be up to date before merging** | The big one. Two PRs can each be green alone and break `main` together (two `0009` migrations, a renamed function the other still calls). This makes the second one merge `main` in and pass CI again first. |
| Resolve conversations before merging | Review comments can't be skipped over. |
| Block force pushes and deletion of `main` | History can't be rewritten. |
| 0 required approvals | PRs that bots open through your GitHub login are authored by you, and GitHub doesn't let anyone approve their own PR. You still review; merging is the approval. |

## Apply it

In the browser: **Settings → Rules → Rulesets → New ruleset → Import a ruleset**, and pick
[`main-ruleset.json`](main-ruleset.json). Or from a terminal with the GitHub CLI:

```bash
gh api -X POST repos/EthanC306/liner-notes-2/rulesets --input docs/agents/main-ruleset.json
```

The check names must match the job names in `.github/workflows/`. If a job is renamed, update the ruleset too,
or the PR will wait forever for a check that no longer exists.

## Also worth turning on

- **Settings → General → Pull Requests → Automatically delete head branches**: merged branches disappear, so
  agents don't build on stale ones.
- **Settings → General → Pull Requests → Allow auto-merge**: later, if you want green PRs to merge themselves
  once you approve. Leave it off until you trust the checks.
- **Settings → Actions → General → Fork pull request workflows**: require approval for all outside
  collaborators (the repo is public).
