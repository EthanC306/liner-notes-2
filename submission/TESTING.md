# Liner Notes Testing and feedback history

A dated log of the testing done on Liner Notes and the feedback received: who tested, what they found, and what
changed as a result (or why nothing did). Dates are local time (Eastern). Commit IDs link to GitHub.

## Who tested

| Who | How |
|---|---|
| **Me (Ethan)** | Used the app with my own Spotify history and the sample data, and reported each problem to Claude Code as I found it. |
| **Automated tests** | 14 tests until December 6, then 558 (plus 21 that need Postgres). Most were written with Claude Code. See the README's [Tests](README.md#tests) section. |
| **CI (GitHub Actions)** | Runs lint, security checks, the tests on SQLite and Postgres, browser tests and a Docker build on every push and pull request. |
| **CodeQL** | GitHub's code scanner. It runs on every pull request and once a week. |
| **Dependabot** | Opens pull requests when a dependency has a new version. |
| **Classmates and instructor** | Discussion posts and critique of the original plan. |

## Log

### Before November 7: the plan

| Date | Who | Found | What changed |
|---|---|---|---|
| TODO | Classmates and instructor (discussion posts and critique) | TODO: what they said | The decisions in [PLAN.md](PLAN.md) came from this feedback, including using the data export instead of Spotify's API. TODO: name which decision came from which comment. |

### November

| Date | Who | Found | What changed |
|---|---|---|---|
| Nov 10 | Me | Pages were slow to load when switching screens. Discover took 2.8 seconds and Mixtape 1.4 seconds. | Added caching of answers, so Discover's first load dropped to 0.8 seconds and later loads to about 11 ms. [`6270a08`](https://github.com/EthanC306/liner-notes-2/commit/6270a08) |
| Nov 10 | Me, planning the class demo | Needed one feature to show end to end in class. | Picked the Rediscovery Mixtape, which became phase 6 of PLAN.md. |
| Nov 11 | Me (design review) | Didn't like the home page: the title was in the wrong place, there were too many things to click, and the "story" page wasn't useful. | Moved the title, made "Try our demo" the main button, switched the accent color to green, and removed the story page. [`39f03c5`](https://github.com/EthanC306/liner-notes-2/commit/39f03c5), [`33db9be`](https://github.com/EthanC306/liner-notes-2/commit/33db9be) |
| Nov 14 | Me | My top ghost said "gone for 0 days." Artists I had played in the last month were counted as ghosts. | Artists played in the last month are no longer ghosts, and the label says "only 2 plays in 6 months" when there were a few stray plays. [`d44c30d`](https://github.com/EthanC306/liner-notes-2/commit/d44c30d) |
| Nov 14 | Automated tests | A new test took about 2 minutes instead of the usual 25 seconds, because uploads waited on Last.fm and MusicBrainz lookups. | Not fixed then. Fixed on Dec 6, when lookups moved to a background worker. [`2d7204f`](https://github.com/EthanC306/liner-notes-2/commit/2d7204f) |
| Nov 15 | Me, preparing a demo for someone else | Needed a version another person could download and run. | Added a Docker image, CI and tagged releases, and published [v1.0.0](https://github.com/EthanC306/liner-notes-2/releases/tag/v1.0.0). [`2f1e550`](https://github.com/EthanC306/liner-notes-2/commit/2f1e550) |
| Nov 15 | TODO: who you showed it to | TODO: their feedback | TODO |
| Nov 15 | Me, testing the Docker version | "Connect Spotify" failed with "Unknown profile key." The browser still held a key from a different database. | The page now logs you out with a clear message when its saved login isn't valid on this server. [`e1de5a6`](https://github.com/EthanC306/liner-notes-2/commit/e1de5a6) |
| Nov 18 | Not recorded | Bad uploads crashed with a server error, and each demo click copied about 62,000 plays. | Bad uploads now get a clear message, and everyone shares one demo listener. Released [v1.1.0](https://github.com/EthanC306/liner-notes-2/releases/tag/v1.1.0). [`b9c8c00`](https://github.com/EthanC306/liner-notes-2/commit/b9c8c00) |
| Nov 20 | Me | Artist photos were placeholders, not real pictures. | Photos now come from a source that returns real images. [`e1de5a6`](https://github.com/EthanC306/liner-notes-2/commit/e1de5a6) |

### December 1 to 3

| Date | Who | Found | What changed |
|---|---|---|---|
| Dec 1 | Me | The Plays/Minutes toggle on the Stats page froze. A November 14 rename left three buttons calling a function that no longer existed. | Fixed all three: the toggle, clicking a genre in the chart, and the dead-weight days filter. [`326d60c`](https://github.com/EthanC306/liner-notes-2/commit/326d60c) |
| Dec 1 | Me | Connect Spotify failed with a server error when an artist appeared in more than one of my top lists. | Each artist's photo is now saved once. [`46e8818`](https://github.com/EthanC306/liner-notes-2/commit/46e8818) |
| Dec 1 | Me | The Over time chart kept showing the same five artists instead of whoever led each month. | The chart now has a line for every artist who led any month. [`46e8818`](https://github.com/EthanC306/liner-notes-2/commit/46e8818) |
| Dec 1 | Me | The Spotify login didn't stick, and the page kept asking me to connect again. | Page loads on `localhost` now go to the address Spotify redirects to, so the login is kept. Finished steps show a green check. [`67fa493`](https://github.com/EthanC306/liner-notes-2/commit/67fa493) |
| Dec 1 | Me | Discover recommended "Lil Peep & Lil Tracy," "lil peep" and "lil tracy" because I listen to Lil Peep and Lil Tracy. | Collaborations and different spellings of artists I already play are skipped. [`67fa493`](https://github.com/EthanC306/liner-notes-2/commit/67fa493) |
| Dec 1 | Me | The AI recommendation notes named the wrong artists and described one band on another band's card. | The AI must copy the exact artist name back, and any note that names a different artist is replaced with a plain one. [`67fa493`](https://github.com/EthanC306/liner-notes-2/commit/67fa493) |
| Dec 1 | Me | The Explore pages were slow because they waited for the AI. | Plain results show right away, and the AI notes replace them when ready. AI answers are cached. [`67fa493`](https://github.com/EthanC306/liner-notes-2/commit/67fa493) |
| Dec 1 | Me | Tested both versions: Ollama on the `api-demo` branch and Claude on `claude-local`. One test, `test_spotify_quick_setup`, failed. | Nothing changed. The failure came from a leftover test setting in my environment, and all 13 tests passed in a clean one. |
| Dec 2 | Me | After logging out and starting a guest session, the chat still showed my previous account's conversation. | The chat clears on every account change, and replies that arrive after a switch are dropped. The server also limits what chat messages can contain. [`9071dbc`](https://github.com/EthanC306/liner-notes-2/commit/9071dbc) |

### December 4 to 6: the security and testing pass

I asked Claude Code for a full security and testing review. Its new tests found bugs as they were written, and
each fix has a test that failed before it. All of it went in through
[pull request #1](https://github.com/EthanC306/liner-notes-2/pull/1).

| Date | Who | Found | What changed |
|---|---|---|---|
| Dec 4–6 | Automated tests | `requirements.txt` was missing `argon2-cffi` and `alembic`, and it listed `pytest` as something the app needs to run. | Moved to hash-pinned lock files generated from `.in` files. [`9b00ce1`](https://github.com/EthanC306/liner-notes-2/commit/9b00ce1) |
| Dec 4–6 | Automated tests | A pattern check used `match(...$)`, which lets a trailing newline through. | All checks use `fullmatch`. [`f1925fc`](https://github.com/EthanC306/liner-notes-2/commit/f1925fc) |
| Dec 4–6 | Concurrency tests | Overlapping uploads deadlocked, playlists doubled, and the shared caches hit duplicate-key errors. | Fixed with per-profile locks and atomic inserts. [`afaeeb9`](https://github.com/EthanC306/liner-notes-2/commit/afaeeb9), tests in [`a0ed040`](https://github.com/EthanC306/liner-notes-2/commit/a0ed040) |
| Dec 4–6 | Fuzz tests | Broken zip files, very deep JSON and wrong value types caused server errors. | They now get a clear error message. [`50fb644`](https://github.com/EthanC306/liner-notes-2/commit/50fb644) |
| Dec 4–6 | Browser tests | The Repeats page was blank, because it was registered in the wrong list. | Fixed, and a test now checks that every page in the navigation has a view. [`71d3fdf`](https://github.com/EthanC306/liner-notes-2/commit/71d3fdf) |
| Dec 4–6 | Test run that hung | One input made the chat's Markdown renderer loop forever. | Fixed, with JavaScript unit tests. [`71d3fdf`](https://github.com/EthanC306/liner-notes-2/commit/71d3fdf) |
| Dec 6 | Me, reviewing the overnight report | Coverage was lowest in the code that calls outside services (`llm.py` 31%, `enrich.py` 51%). The Docker image hadn't been built, because Docker doesn't run in my WSL setup. | Left the coverage as is. The Docker build was left to CI, which built it successfully once the lock check below was fixed. |
| Dec 6 | CI ([run](https://github.com/EthanC306/liner-notes-2/actions/runs/47621487871)) | The lock-file check failed. It rebuilt the locks from scratch, so any new release of a dependency (FastAPI 0.165.2 that day) failed CI. | The check now starts from the committed versions. [`4c6c814`](https://github.com/EthanC306/liner-notes-2/commit/4c6c814). The [next run](https://github.com/EthanC306/liner-notes-2/actions/runs/47622812068) passed. |
| Dec 6 | CodeQL (alerts 1–3) | Two regexes: the email check could take a very long time on some inputs, and the control-character pattern used overly wide ranges. | Replaced with plain string checks, tested to give the same results on 150,000 generated strings. [`17b8959`](https://github.com/EthanC306/liner-notes-2/commit/17b8959) |
| Dec 6 | CodeQL (alert 4) | "Weak hashing of sensitive data" in `security.py`. | Dismissed as a false positive. That function hashes random 256-bit tokens, and passwords use Argon2id. |
| Dec 6 | Me, reviewing the changes | Two comments were wrong (one said limits were per IP when they were per profile, and one named a function that doesn't exist). A "write" rate limit was defined but never used. | Fixed the comments, and applied the write limit to saving mixtapes and local tags. [`d57006b`](https://github.com/EthanC306/liner-notes-2/commit/d57006b), [`e45ca72`](https://github.com/EthanC306/liner-notes-2/commit/e45ca72) |
| Dec 6 | Me, reviewing the changes | With several server processes, each one paced its own MusicBrainz requests, so together they broke the one-request-per-second rule. | Requests are now paced across all processes through the database. [`aef361e`](https://github.com/EthanC306/liner-notes-2/commit/aef361e). The general rate limits have the same problem and still do; it's listed as a known issue in the README. |
| Dec 6 | Last.fm (my API key changed) | Genres went empty. When a Last.fm lookup fails, the artist is saved as having no genres and is never looked up again. | A fix with tests is written but not committed yet. Until then it's a known issue in the README. |
| Dec 6 | Dependabot ([#2](https://github.com/EthanC306/liner-notes-2/pull/2), [#3](https://github.com/EthanC306/liner-notes-2/pull/3)) | Newer Python Docker image (3.12 to 3.15), and updates to 10 GitHub Actions. CI passes on both. | Not merged. TODO: your reason. |

### December 7 to 8

| Date | Who | Found | What changed |
|---|---|---|---|
| Dec 7 | CodeQL weekly scan ([run](https://github.com/EthanC306/liner-notes-2/actions/runs/47856851112)) | Nothing new. | — |
| Dec 8 | Me, with Claude Code | Followed the README from a fresh clone of GitHub: signup, logout, login and uploading a 31,146-play sample export all worked. | Nothing needed to change. The Docker steps weren't tried, because Docker doesn't run in my WSL setup. |
| Dec 8 | Me, writing [REQUIREMENTS.md](REQUIREMENTS.md) | PLAN.md says missing years and genres show as "Unknown", but no page shows an "Unknown" group. | Not fixed. Marked partly done in REQUIREMENTS.md. |
