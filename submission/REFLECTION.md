# Reflection: the role of LLMs in Liner Notes

## What I used, and for what

I used one coding agent: **Claude Code**, running Claude Opus 5.5. I used it from November 14, 2026 to the end
of the project. 29 of the 34 commits I made (not counting Dependabot's) came from Claude Code, and each ends with a
`Co-Authored-By: Claude` line. The first four commits (November 7 to 14: the demo, playlist creation, login and
signup, and styling) were mine alone. The app itself also uses Claude through the Anthropic API, but this
reflection is about building the project. The README's [How LLMs were used](README.md#how-llms-were-used) section
covers the app.

| Area | How I used the LLM |
|---|---|
| **Requirements** | Very little. The requirements in [PLAN.md](PLAN.md) came from the course discussion posts and critique. At the end, Claude Code wrote [REQUIREMENTS.md](REQUIREMENTS.md) by checking each requirement against the code. |
| **Architecture** | I set the main choices myself in PLAN.md: FastAPI, Postgres with a SQLite fallback, a plain JavaScript front end, and uploads instead of the Spotify API. Claude Code made the later structural changes I asked for: database migrations with Alembic, a background worker for lookups, and replacing profile keys with accounts and sessions. |
| **Code** | Most features after November 14: the page sections and their URLs, Spotify login, Repeats, Discover, the "Ask your data" chat and the AI notes. |
| **Security** | One long session on December 6 (18 commits) hardened the app: CSRF checks, rate limits, limits on the upload parser, input validation, PKCE for the Spotify login, and a locked-down Docker image. |
| **Testing** | Most of the 558 tests, including concurrency, load, fuzz and browser tests. Before that, the project had 14 tests, none of them for the front end. |
| **Documentation** | The README's Status, How to build and run, and External code sections. Also a `notes/` folder with one explainer per system, so I could follow code I hadn't typed myself. |

## What worked

**Fast, large features.** Claude Code built whole features in one sitting, across the backend, the front end and
the tests. Two examples: the chat (December 1), and the switch from Ollama to Claude for the AI notes.

**Writing a test before the fix.** The best habit was having it write a test that fails, then fix the code. The
concurrency tests in `tests/test_concurrency.py` each failed before their fix. They found real problems I hadn't
noticed: uploads deadlocking, playlists doubling, and duplicate-key errors on the shared caches. The notes call
this "put the bug back and check a test fails."

**Guarding the AI inside the app.** Claude Code helped design the rule that the AI may only reorder and describe a
fixed list of candidates. That only became strict after the model got things wrong (see below). Now the code
checks each AI answer and drops anything that isn't on the list.

**Explaining its own work.** The `notes/` folder was useful. I could read why `fullmatch` is used instead of
`match(...$)`, or how the upload size limit works, without asking again.

## Where it was wrong, and how I found out

**A rename that broke three buttons.** The November 14 refactor that split the app into sections renamed
`render()` to `rerender()` but left three callers using the old name. The Plays/Minutes toggle, clicking a genre
in the chart, and the dead-weight days filter all stopped working. Nothing caught it, because there were no
front-end tests yet. I found it on December 1, when those buttons did nothing.

**A page that was blank.** The Repeats page was registered in the wrong list (`QUICK_VIEWS` instead of `VIEWS`),
so it threw an error and showed nothing. A browser test caught it. Now a test checks that every page in the
navigation has a view.

**Comments and code that didn't match.** Claude Code wrote comments that stated wrong things with confidence.
One said the lookup limits were per IP address, when they were per profile. The mailer referred to
`auth._email`, which doesn't exist. A "write" rate limit was defined and described, but never used anywhere. I
found these in a review pass later that day and fixed them in commits `d57006b` and `e45ca72`.

**Code that was correct for one process only.** Each server process waited between its own MusicBrainz requests.
With several processes running, the app broke MusicBrainz's one-request-per-second rule. The general rate limits
have the same flaw, and that one is still a known issue in the README. Problems like this only show up when you ask how
the app behaves with more than one process. A single-process test never shows them.

**Dependency mistakes.** The original `requirements.txt` was missing `argon2-cffi` and `alembic`, and it listed
`pytest` as something the app needs to run. Later, the CI check Claude Code wrote failed whenever any dependency
released a new version, even though nothing in the project had changed. I found out when CI went red after FastAPI
0.165.2 came out.

**Risky regexes.** CodeQL, a code scanner in CI, flagged two regexes Claude Code had written. One was the email
check, which could take a very long time on some inputs. They were replaced with plain string checks, which were
tested to give the same results.

**The AI in the app making things up.** Early recommendation notes named the wrong artists. Sometimes the model
mixed up which line it was describing, or added a collaboration that doesn't exist. Reading the notes against my
own listening history showed the problem. The fix: the model must copy the exact artist name back, and any note
that names another artist gets replaced.

**Documents going stale.** PLAN.md still describes Ollama, which was replaced on December 1. Writing
REQUIREMENTS.md against the code also turned up a promise that was never fully kept. PLAN.md says missing years
and genres show as "Unknown", but no page shows an "Unknown" group.

## What I would do differently

1. **Get tests in from the start.** Real tests only arrived on December 6. The broken buttons sat for over two
   weeks because nothing checked them. A few browser tests in week one would have caught them on the same day.
2. **Work in smaller pieces.** The December 6 session made 18 commits in a day. That was more than I could review
   carefully, and the wrong comments and the unused rate limit got through. Fewer changes per review would have
   been easier to check.
3. **Don't trust comments or docs just because they sound sure.** Most of the mistakes above were confident
   statements that were wrong. I would ask the agent to point to the code or the test behind each claim.
4. **Update PLAN.md when a plan changes,** not at the end. Dropping Ollama and replacing profile keys were big
   changes, and the plan should have said so on the day they happened.
5. **Test with more than one server process early,** since that is how it would run if deployed.

*This reflection was drafted with Claude Code from the project's commit history and notes, then edited by me.*
