"""Check that the Alembic migrations form one straight line, and say what the next one should be called.

    python scripts/check_migrations.py                    # check backend/migrations/versions
    python scripts/check_migrations.py --base origin/main  # also check new migrations start from main's newest one
    python scripts/check_migrations.py --next              # print the next revision id (e.g. 0009)

Why: several people (and bots) work in parallel. Two pull requests that each add "0009" on top of "0008" both pass
on their own, but once both merge, Alembic has two heads and the app refuses to start. This catches that early and
explains the fix, instead of leaving a red main branch for the morning.

Rules (the app's migrations have always followed them):
* each file is NNNN_some_name.py and declares revision = "NNNN" (four digits, matching the file name);
* revisions are unique, exactly one has down_revision = None (the baseline), and each other one points at the one
  before it: 0002 -> 0001, 0003 -> 0002, ... No branches, no merge migrations;
* with --base REF: every migration this branch adds comes after the newest one on REF. If REF has moved on (someone
  else's migration merged first), renumber yours and point it at theirs.

The files are read with ast, never imported, so this runs without the app's dependencies.
"""
from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess  # runs git, with fixed arguments  # nosec B404
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSIONS = "backend/migrations/versions"
_NAME = re.compile(r"(\d{4})_[a-z0-9_]+\.py")


@dataclass(frozen=True)
class Migration:
    file: str
    revision: str | None
    down_revision: str | None | tuple


def _assigned(tree: ast.Module, name: str):
    """The literal value assigned to a module-level `name` (plain or annotated assignment), or ... if absent."""
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return ast.literal_eval(node.value)
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            return ast.literal_eval(node.value) if node.value is not None else None
    return ...


def read(files: dict[str, str]) -> list[Migration]:
    """Migrations from {file name: source}."""
    out = []
    for file, source in sorted(files.items()):
        tree = ast.parse(source, filename=file)
        out.append(Migration(file, _assigned(tree, "revision"), _assigned(tree, "down_revision")))
    return out


def problems(migrations: list[Migration]) -> list[str]:
    """Everything wrong with the chain, as sentences that say how to fix it. Empty means it's fine."""
    found = []
    by_rev: dict[str, Migration] = {}
    for m in migrations:
        match = _NAME.fullmatch(m.file)
        if not match:
            found.append(f"{m.file}: name it NNNN_short_description.py (four digits, lowercase, underscores).")
            continue
        if not isinstance(m.revision, str):
            found.append(f"{m.file}: has no revision = \"{match[1]}\" line.")
            continue
        if m.revision != match[1]:
            found.append(f"{m.file}: revision is {m.revision!r} but the file name says {match[1]!r}. Make them match.")
        if m.down_revision is ...:
            found.append(f"{m.file}: has no down_revision line.")
            continue
        if isinstance(m.down_revision, (tuple, list)):
            found.append(f"{m.file}: is a merge migration (down_revision is a tuple). This repo keeps one straight "
                         "line: delete it, renumber the later migration and point it at the newest one instead.")
            continue
        if m.revision in by_rev:
            found.append(f"{m.file} and {by_rev[m.revision].file} both claim revision {m.revision}. Two branches "
                         "added a migration at once: renumber the newer one (see --next) and point its "
                         "down_revision at the other.")
            continue
        by_rev[m.revision] = m
    if found:
        return found

    roots = [m for m in by_rev.values() if m.down_revision is None]
    if len(roots) != 1:
        found.append(f"Exactly one migration should have down_revision = None (the baseline); found "
                     f"{len(roots)}: {', '.join(sorted(m.file for m in roots)) or 'none'}.")
    children: dict[str, list[Migration]] = {}
    for m in by_rev.values():
        if m.down_revision is None:
            continue
        if m.down_revision not in by_rev:
            found.append(f"{m.file}: down_revision {m.down_revision!r} doesn't exist. Point it at the newest "
                         f"migration ({newest(list(by_rev.values()))}).")
        children.setdefault(m.down_revision, []).append(m)
    for parent, kids in sorted(children.items()):
        if len(kids) > 1:
            found.append(f"{', '.join(sorted(k.file for k in kids))} all come straight after {parent}, so Alembic would "
                         "have two heads. Keep the one that merged first; renumber the other to come after it.")
    for m in by_rev.values():
        if m.down_revision is not None and m.down_revision in by_rev and int(m.revision) != int(m.down_revision) + 1:
            found.append(f"{m.file}: revision {m.revision} should come straight after {m.down_revision} "
                         f"(expected {int(m.down_revision) + 1:04d}).")
    return found


def newest(migrations: list[Migration]) -> str | None:
    revs = [m.revision for m in migrations if isinstance(m.revision, str) and m.revision.isdigit()]
    return max(revs, key=int) if revs else None


def next_revision(migrations: list[Migration]) -> str:
    top = newest(migrations)
    return f"{int(top) + 1:04d}" if top else "0001"


def problems_against_base(branch: list[Migration], base: list[Migration], base_name: str) -> list[str]:
    """New migrations on this branch must all come after the newest one on the base branch."""
    base_files = {m.file for m in base}
    base_top = newest(base)
    found = []
    for m in branch:
        if m.file in base_files or base_top is None or not isinstance(m.revision, str) or not m.revision.isdigit():
            continue
        if int(m.revision) <= int(base_top):
            found.append(f"{m.file}: {base_name} already has migrations up to {base_top}, so this one is out of date. "
                         f"Merge {base_name} in, rename it to {int(base_top) + 1:04d}_..., and set revision = "
                         f"\"{int(base_top) + 1:04d}\" and down_revision = \"{base_top}\".")
    return found


def working_tree() -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in (ROOT / VERSIONS).glob("*.py")}


def at_ref(ref: str) -> dict[str, str]:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=ROOT, check=True,  # noqa: S607  # nosec B603 B607
                              capture_output=True, text=True).stdout
    names = [n for n in git("ls-tree", "--name-only", f"{ref}:{VERSIONS}").split() if n.endswith(".py")]
    return {n: git("show", f"{ref}:{VERSIONS}/{n}") for n in names}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", help="a git ref (e.g. origin/main): new migrations must come after its newest one")
    ap.add_argument("--next", action="store_true", help="print the revision id the next migration should use")
    args = ap.parse_args(argv)

    migrations = read(working_tree())
    if args.next:
        print(next_revision(migrations))
        return 0
    found = problems(migrations)
    if args.base:
        try:
            base = read(at_ref(args.base))
        except subprocess.CalledProcessError as e:
            print(f"Couldn't read {VERSIONS} at {args.base}: {e.stderr.strip()}", file=sys.stderr)
            return 2
        found += problems_against_base(migrations, base, args.base)
    for p in found:
        print(f"::error::{p}" if "GITHUB_ACTIONS" in os.environ else p)
    if not found:
        print(f"Migrations OK: {len(migrations)} in one line, newest {newest(migrations)}.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
