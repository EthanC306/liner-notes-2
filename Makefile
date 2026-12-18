# Short commands. `make` = start the site at http://127.0.0.1:8000
.PHONY: run run-fake-spotify setup demo test test-postgres stress e2e smoke check lock

PY := .venv/bin/python

run:
	cd backend && ../.venv/bin/uvicorn main:app --reload

run-fake-spotify:  ## same, but "Connect Spotify" uses sample data instead of a real Spotify login
	cd backend && SPOTIFY_FAKE=1 ../.venv/bin/uvicorn main:app --reload

setup:  ## first time only: install the locked, hash-checked dependencies and generate demo data
	python3 -m venv .venv && .venv/bin/pip install --require-hashes -r requirements-dev.txt
	$(MAKE) demo

demo:
	$(PY) scripts/make_sample_export.py --seed-db
	$(PY) scripts/make_sample_export.py --friend

test:  ## unit, API, security, migration and concurrency tests (SQLite) + the frontend's JS tests
	$(PY) -m pytest -q

test-postgres:  ## the same suite on a throwaway local Postgres (pgserver; no Docker needed)
	$(PY) scripts/with_postgres.py $(PY) -m pytest -q

stress:  ## load and concurrency against a 3-worker server
	$(PY) -m pytest -q -m stress -s

e2e:  ## the real page in Chromium (first time: .venv/bin/playwright install chromium)
	$(PY) -m pytest -q -m e2e

smoke:  ## check a deployed copy: make smoke LIVE_URL=https://<your app>.onrender.com (makes and erases one account)
	LIVE_URL=$(LIVE_URL) $(PY) -m pytest -q smoke

check:  ## lint, security lint, known-vulnerability audit of the locked dependencies
	.venv/bin/ruff check backend scripts tests smoke
	.venv/bin/bandit -q -c pyproject.toml -r backend scripts
	.venv/bin/pip-audit --require-hashes --disable-pip -r requirements.txt

lock:  ## after editing requirements*.in: re-pin everything with hashes
	uv pip compile --universal --generate-hashes --python-version 3.12 requirements.in -o requirements.txt
	uv pip compile --universal --generate-hashes --python-version 3.12 requirements-dev.in -o requirements-dev.txt
