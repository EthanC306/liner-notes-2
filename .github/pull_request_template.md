<!-- Keep it short and true. If CI is red or something is unfinished, say so in the first line. -->

Fixes #<!-- issue number -->

## What changed and why

<!-- One or two sentences a reviewer can read in ten seconds. -->

## How it was tested

<!-- The test(s) you added or changed, and which commands you ran (make ready, make test-postgres, make e2e). -->

## Reviewer needs to

<!-- Anything outside the code: a new environment variable on Render, a migration, a Spotify/Last.fm setting.
     Write "Nothing" if nothing. -->

## Checklist

- [ ] One issue, one PR; nothing unrelated folded in
- [ ] A test that fails without this change (or a human added `no-test-needed`)
- [ ] No test skipped, xfailed, weakened or deleted
- [ ] `make ready` passes locally; `main` merged in recently
- [ ] Works on SQLite and Postgres (CI runs both)
- [ ] New migration? Numbered with `make next-migration`, chained to the newest one
- [ ] README updated if a user would notice the change
- [ ] No secrets, debug output, or local paths
