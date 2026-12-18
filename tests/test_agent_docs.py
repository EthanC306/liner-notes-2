"""The agent guides (AGENTS.md, CLAUDE.md, docs/agents/, .claude/agents/) stay true: every file path they mention
exists, every specialist is well-formed, and the dispatcher's table lists each one. Agents follow these files
literally, so a stale path sends them looking for code that moved."""
from __future__ import annotations

import re

import pytest

from conftest import ROOT

AGENTS_DIR = ROOT / ".claude" / "agents"
DISPATCH = ROOT / "docs" / "agents" / "README.md"
GUIDES = [ROOT / "AGENTS.md", ROOT / "CLAUDE.md", *sorted((ROOT / "docs" / "agents").glob("*.md")),
          *sorted(AGENTS_DIR.glob("*.md"))]
_CODE = re.compile(r"`([^`\s]+)`")
# A path into the repo: starts with one of its top-level folders (bare names like `index.html` are ambiguous).
_PATHLIKE = re.compile(r"(backend|frontend|tests|scripts|smoke|docs|\.github|\.claude)(/[\w.-]*)+")
_PLACEHOLDER = re.compile(r"NNNN|NAME|<|>|\*|\.\.\.|^/|^http|^\$|^[A-Z_]+=")
_FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)


def agent_files():
    return sorted(AGENTS_DIR.glob("*.md"))


def frontmatter(path):
    m = _FRONT.match(path.read_text(encoding="utf-8"))
    assert m, f"{path.name} must start with --- frontmatter ---"
    out = {}
    for line in m[1].splitlines():
        key, _, value = line.partition(":")
        out[key.strip()] = value.strip()
    return out


def mentioned_paths(text):
    for token in _CODE.findall(text):
        token = token.rstrip(".,:;)")
        if _PLACEHOLDER.search(token) or not _PATHLIKE.fullmatch(token):
            continue
        yield token


def test_there_are_specialists():
    assert len(agent_files()) >= 6


@pytest.mark.parametrize("path", agent_files(), ids=lambda p: p.stem)
def test_specialist_is_well_formed(path):
    meta = frontmatter(path)
    assert meta.get("name") == path.stem, "the name in the frontmatter must match the file name"
    assert len(meta.get("description", "")) >= 60, "the description says when to use it; make it specific"
    body = path.read_text(encoding="utf-8")
    assert "AGENTS.md" in body, "every specialist defers to AGENTS.md"
    assert "## Tests" in body or path.stem == "pr-gatekeeper", "say which tests to run"


def test_the_dispatcher_lists_every_specialist():
    table = DISPATCH.read_text(encoding="utf-8")
    missing = [p.stem for p in agent_files() if f"`{p.stem}`" not in table]
    assert not missing, f"add these to the table in docs/agents/README.md: {missing}"


@pytest.mark.parametrize("path", GUIDES, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_path_mentioned_exists(path):
    text = path.read_text(encoding="utf-8")
    missing = []
    for token in mentioned_paths(text):
        candidates = [ROOT / token, path.parent / token]
        if not any(c.exists() for c in candidates):
            missing.append(token)
    assert not missing, f"{path.relative_to(ROOT)} mentions paths that don't exist: {missing}"


def test_the_checker_catches_a_stale_path():
    text = "see `backend/nope.py`, `make ready`, `origin/main`, `backend/migrations/versions/NNNN_x.py`"
    assert list(mentioned_paths(text)) == ["backend/nope.py"]
