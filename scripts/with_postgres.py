"""Run a command with TEST_DATABASE_URL pointing at a throwaway local Postgres, then delete it.

    python scripts/with_postgres.py python -m pytest -q

Uses pgserver (a pip-installable Postgres; see requirements-dev.in), so no Docker or system Postgres is needed.
The server listens on a Unix socket in a temp folder only, never on a network port.
"""
from __future__ import annotations

import os
import subprocess  # runs the command given on our own command line  # nosec B404
import sys
import tempfile

import pgserver


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    with tempfile.TemporaryDirectory(prefix="linernotes-pg-") as data:
        server = pgserver.get_server(data, cleanup_mode="delete")
        server.psql("CREATE DATABASE ln_test;")
        url = server.get_uri("ln_test").replace("postgresql://", "postgresql+psycopg://", 1)
        print(f"Postgres for tests: {url}", flush=True)
        try:
            return subprocess.call(sys.argv[1:], env={**os.environ, "TEST_DATABASE_URL": url})  # nosec B603
        finally:
            server.cleanup()


if __name__ == "__main__":
    sys.exit(main())
