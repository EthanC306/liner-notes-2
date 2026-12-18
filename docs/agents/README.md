# Which agent for which task (the dispatcher's guide)

Liner Notes has a specialist agent for each area of the app, in [`.claude/agents/`](../../.claude/agents/). Each one
holds that area's design, key files, pitfalls and the exact tests to run. Claude Code loads them as subagents
(assign by name); any other agent (ChatGPT, Codex, Copilot, ...) should be told: *"Read AGENTS.md and
.claude/agents/NAME.md before starting."*

## Pick by what the task touches

| If the issue is about... | Assign | Labels that usually mean it |
|---|---|---|
| Uploading the Spotify export, parsing, limits, duplicates, "my upload failed" | `upload-pipeline` | uploads |
| Connect/log in with Spotify, background sync, tokens, Guess page, artist images | `spotify-sync` | spotify |
| A number or chart is wrong, a new stat, filters, Compare, Mixtape tracklist | `stats-pages` | stats |
| Login, signup, passwords, sessions, guests, CSRF, rate limits, delete/export my data | `auth-accounts` | security |
| A new table or column, a migration, slow queries, deadlocks, the production DB | `database-migrations` | database, performance |
| Page layout, nav, charts, routing, CSP errors, browser tests failing | `frontend-browser` | frontend, ux |
| Genres/years, Discover, Swipe, Song of the Day, AI summary, chat | `discovery-ai` | enrichment, ai, swipe |
| CI red for non-app reasons, workflows, Docker, env vars, Render, releases | `ci-deploy` | ci, deploy, dx |
| Reviewing a finished PR, or the morning triage of all open PRs | `pr-gatekeeper` | |

**Spans two areas?** Assign the specialist for the area holding most of the change, and have it read the other
specialist's file too. A schema change always involves `database-migrations` rules, whoever does it.

## Running many agents at once (the overnight playbook)

1. **One issue per agent, one agent per issue.** Never give two agents the same issue or let one push to
   another's PR.
2. **Avoid known collisions** when choosing tonight's batch:
   - At most **one PR that adds a migration** at a time. A second one will have to renumber after the first merges.
   - Only one agent in `frontend/app.js` at a time if you can help it; never schedule issue #36 (splitting it)
     alongside other frontend work.
   - `backend/main.py` is shared by uploads, stats and routes: prefer issues that touch different functions.
3. **Prompt each agent with**: the issue number, its specialist, and "Follow AGENTS.md. Open one PR, don't merge,
   run `make ready` before pushing, keep going until CI is green or explain what blocks you in the PR."
4. **In the morning**: ask `pr-gatekeeper` to triage every open PR. Merge in its suggested order. After each merge,
   the remaining PRs must merge `main` in and pass again before they can merge (the branch ruleset enforces it).

## Keeping these files true

The files name real paths, and `tests/test_agent_docs.py` fails if a path they mention stops existing or an agent
file is malformed or missing from the table above. When you move or rename code, update the specialist file in the
same PR.
