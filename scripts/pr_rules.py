"""House rules for a pull request, checked by CI (.github/workflows/pr-rules.yml). Run it yourself before pushing:

    python scripts/pr_rules.py --base origin/main

Rules (see AGENTS.md for why):
1. A change to the app (backend/, frontend/ code, scripts/, Dockerfile, docker-entrypoint.sh) comes with a change
   under tests/ or smoke/. Escape hatch: the `no-test-needed` label, added by a human.
2. No test is skipped, xfailed or deleted to get green. Escape hatch: the `test-change-approved` label, added by a
   human.
3. Warnings only (they never fail the check): no "Fixes #N" / "Refs #N" in the description, or a very large diff.

Labels and the description come from the environment (PR_LABELS: comma-separated, PR_BODY), never from the
command line, so nothing in them is ever run by a shell.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess  # runs git, with fixed arguments  # nosec B404
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NO_TEST_LABEL = "no-test-needed"
TEST_CHANGE_LABEL = "test-change-approved"
BIG_DIFF = 800  # changed lines; bigger PRs are hard to review and collide with everyone else's

_APP_CODE = re.compile(r"(backend/.+\.(py|ini|mako)|frontend/[^/]+\.(js|html|css)|scripts/.+\.py|Dockerfile|"
                       r"docker-entrypoint\.sh)")
_TESTS = re.compile(r"(tests|smoke)/.+")
_SKIP = re.compile(r"pytest\.(skip|xfail)\s*\(|@pytest\.mark\.(skip|skipif|xfail)\b|\.skip\(|\bit\.skip\b|"
                   r"\btest\.skip\b|\btodo\(")
_TEST_DEF = re.compile(r"^\s*(async\s+)?def\s+test_\w+|^\s*(test|it)\(\s*[\"']")
_ISSUE = re.compile(r"\b(fix(e[sd])?|close[sd]?|resolve[sd]?|refs?)\s+#\d+", re.I)


@dataclass
class Diff:
    files: list[str]
    added: dict[str, list[str]] = field(default_factory=dict)  # file -> added lines
    removed: dict[str, list[str]] = field(default_factory=dict)  # file -> removed lines


@dataclass
class Verdict:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def parse_unified_diff(text: str) -> Diff:
    """Files and added/removed lines from `git diff` output. File headers (---/+++) only count between a
    "diff --git" line and the first hunk, so a removed line that starts with "--" is still a removed line."""
    diff = Diff(files=[])
    current = old_path = None
    in_header = False
    for line in text.splitlines():
        if line.startswith("diff --git "):
            in_header, current, old_path = True, None, None
            renamed_to = line.rsplit(" b/", 1)[-1]  # also lists renames and binary files, which have no +++ line
            if renamed_to not in diff.files:
                diff.files.append(renamed_to)
        elif in_header and line.startswith("--- "):
            old_path = line[6:] if line.startswith("--- a/") else None
        elif in_header and line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else old_path  # a deleted file has only the --- side
            if current and current not in diff.files:
                diff.files.append(current)
        elif line.startswith("@@"):
            in_header = False
        elif current and not in_header and line.startswith("+"):
            diff.added.setdefault(current, []).append(line[1:])
        elif current and not in_header and line.startswith("-"):
            diff.removed.setdefault(current, []).append(line[1:])
    return diff


def check(diff: Diff, labels: set[str], body: str) -> Verdict:
    v = Verdict()
    app = [f for f in diff.files if _APP_CODE.fullmatch(f)]
    tests = [f for f in diff.files if _TESTS.fullmatch(f)]
    if app and not tests and NO_TEST_LABEL not in labels:
        v.errors.append(f"This changes app code ({', '.join(app[:5])}{', ...' if len(app) > 5 else ''}) but no test. "
                        "Every fix or feature needs a test that fails without it (AGENTS.md). If a test truly can't "
                        f"apply, ask a human to add the '{NO_TEST_LABEL}' label.")

    if TEST_CHANGE_LABEL not in labels:
        for f in tests:
            skips = [ln.strip() for ln in diff.added.get(f, []) if _SKIP.search(ln)]
            if skips:
                v.errors.append(f"{f} adds a skip/xfail ({skips[0][:80]}). Fix the cause instead. If a skip is "
                                f"really right, ask a human for the '{TEST_CHANGE_LABEL}' label.")
            gone = sum(bool(_TEST_DEF.search(ln)) for ln in diff.removed.get(f, []))
            new = sum(bool(_TEST_DEF.search(ln)) for ln in diff.added.get(f, []))
            if gone > new:
                v.errors.append(f"{f} removes {gone - new} test(s). Don't delete tests to get green. If they're "
                                f"obsolete, ask a human for the '{TEST_CHANGE_LABEL}' label.")

    if not _ISSUE.search(body or ""):
        v.warnings.append("No 'Fixes #N' or 'Refs #N' in the description: link the issue this works on.")
    size = sum(len(x) for x in diff.added.values()) + sum(len(x) for x in diff.removed.values())
    if size > BIG_DIFF:
        v.warnings.append(f"{size} changed lines. Big PRs collide with parallel work; split it if you can.")
    return v


def git_diff(base: str) -> str:
    return subprocess.run(["git", "diff", "--no-color", "--unified=0", f"{base}...HEAD"],  # noqa: S607  # nosec
                          cwd=ROOT, check=True, capture_output=True, text=True).stdout


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", default="origin/main", help="the branch this PR merges into (default origin/main)")
    args = ap.parse_args(argv)
    labels = {x.strip() for x in os.environ.get("PR_LABELS", "").split(",") if x.strip()}
    body = os.environ.get("PR_BODY", "")
    v = check(parse_unified_diff(git_diff(args.base)), labels, body)
    gha = "GITHUB_ACTIONS" in os.environ
    for w in v.warnings:
        print(f"::warning::{w}" if gha else f"warning: {w}")
    for e in v.errors:
        print(f"::error::{e}" if gha else f"error: {e}")
    if not v.errors:
        print("PR rules OK.")
    return 1 if v.errors else 0


if __name__ == "__main__":
    sys.exit(main())
