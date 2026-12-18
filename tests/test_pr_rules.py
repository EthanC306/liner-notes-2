"""scripts/pr_rules.py: the pull request house rules CI enforces (a test with every change, no skipping or deleting
tests to get green)."""
from __future__ import annotations

import sys

from conftest import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import pr_rules as pr  # noqa: E402

SKIP = "pytest." + "skip"  # spelled in two parts so this file doesn't trip the rule it tests
MARK_SKIP = "@pytest.mark." + "skip"


def git_diff(*files: tuple[str, list[str], list[str]]) -> str:
    """A `git diff --unified=0` for (path, removed lines, added lines)."""
    out = []
    for path, removed, added in files:
        out += [f"diff --git a/{path} b/{path}", "index 1..2 100644", f"--- a/{path}", f"+++ b/{path}",
                f"@@ -1,{len(removed)} +1,{len(added)} @@"]
        out += [f"-{x}" for x in removed] + [f"+{x}" for x in added]
    return "\n".join(out) + "\n"


def verdict(text: str, labels=(), body="Fixes #1"):
    return pr.check(pr.parse_unified_diff(text), set(labels), body)


def test_app_change_with_a_test_passes():
    v = verdict(git_diff(("backend/stats.py", [], ["x = 1"]), ("tests/test_app.py", [], ["def test_x(): pass"])))
    assert v.errors == [] and v.warnings == []


def test_app_change_without_a_test_fails():
    v = verdict(git_diff(("backend/stats.py", [], ["x = 1"])))
    assert len(v.errors) == 1 and "no test" in v.errors[0]


def test_frontend_change_without_a_test_fails_and_smoke_counts_as_a_test():
    assert verdict(git_diff(("frontend/app.js", [], ["let a;"]))).errors
    assert not verdict(git_diff(("frontend/app.js", [], ["let a;"]), ("smoke/test_live.py", [], ["# x"]))).errors


def test_docs_only_change_needs_no_test():
    v = verdict(git_diff(("README.md", [], ["words"]), (".claude/agents/x.md", [], ["words"])))
    assert v.errors == []


def test_the_no_test_label_lets_it_through():
    assert verdict(git_diff(("backend/stats.py", [], ["x = 1"])), labels=[pr.NO_TEST_LABEL]).errors == []


def test_adding_a_skip_fails():
    lines = [f"    {SKIP}('flaky')", MARK_SKIP + "(reason='later')", "@pytest.mark." + "xfail",
             "test." + "skip('x', () => {})"]
    for line in lines:
        v = verdict(git_diff(("tests/test_app.py", [], [line])))
        assert any("skip/xfail" in e for e in v.errors), line


def test_deleting_tests_fails_but_renaming_one_passes():
    gone = verdict(git_diff(("tests/test_app.py", ["def test_a():", "    assert f()"], [])))
    assert any("removes 1 test" in e for e in gone.errors)
    renamed = verdict(git_diff(("tests/test_app.py", ["def test_a():"], ["def test_a_better():"])))
    assert renamed.errors == []


def test_deleting_a_whole_test_file_is_caught():
    text = ("diff --git a/tests/test_old.py b/tests/test_old.py\ndeleted file mode 100644\n"
            "--- a/tests/test_old.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-def test_one():\n-    pass\n")
    v = verdict(text)
    assert any("removes 1 test" in e for e in v.errors)


def test_the_label_allows_test_changes():
    v = verdict(git_diff(("tests/test_app.py", ["def test_a():"], [f"    {SKIP}('x')"])), labels=[pr.TEST_CHANGE_LABEL])
    assert v.errors == []


def test_a_removed_line_starting_with_dashes_is_not_a_file_header():
    d = pr.parse_unified_diff(git_diff(("backend/x.sql", ["-- a comment"], [])))
    assert d.files == ["backend/x.sql"] and d.removed["backend/x.sql"] == ["-- a comment"]


def test_renames_without_content_are_listed():
    d = pr.parse_unified_diff("diff --git a/backend/a.py b/backend/b.py\nsimilarity index 100%\n"
                              "rename from backend/a.py\nrename to backend/b.py\n")
    assert d.files == ["backend/b.py"]


def test_warnings_never_fail():
    big = git_diff(("docs.md", [], ["line"] * (pr.BIG_DIFF + 1)))
    v = verdict(big, body="no issue here")
    assert v.errors == [] and len(v.warnings) == 2


def test_main_reads_labels_and_body_from_the_environment(monkeypatch, capsys):
    monkeypatch.setattr(pr, "git_diff", lambda base: git_diff(("backend/stats.py", [], ["x = 1"])))
    monkeypatch.setenv("PR_BODY", "Refs #37")
    monkeypatch.setenv("PR_LABELS", "")
    assert pr.main(["--base", "main"]) == 1
    monkeypatch.setenv("PR_LABELS", f"bug, {pr.NO_TEST_LABEL}")
    assert pr.main(["--base", "main"]) == 0
    assert "PR rules OK" in capsys.readouterr().out
