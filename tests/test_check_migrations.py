"""scripts/check_migrations.py: the guard that stops two parallel pull requests from both adding "the next"
migration and leaving main with two Alembic heads."""
from __future__ import annotations

import subprocess
import sys


from conftest import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import check_migrations as cm  # noqa: E402


def mig(rev: str, down, name: str = "step") -> tuple[str, str]:
    return f"{rev}_{name}.py", f'revision: str = "{rev}"\ndown_revision = {down!r}\n'


def chain(*pairs) -> list[cm.Migration]:
    return cm.read(dict(mig(*p) for p in pairs))


def test_the_repo_itself_is_one_straight_line():
    migrations = cm.read(cm.working_tree())
    assert cm.problems(migrations) == []
    assert cm.next_revision(migrations) == f"{int(cm.newest(migrations)) + 1:04d}"


def test_a_straight_line_passes():
    assert cm.problems(chain(("0001", None), ("0002", "0001"), ("0003", "0002"))) == []


def test_two_migrations_after_the_same_one_are_two_heads():
    found = cm.problems(cm.read(dict([mig("0001", None), mig("0002", "0001", "a"), mig("0003", "0002"),
                                      ("0003_other.py", 'revision = "0003"\ndown_revision = "0002"\n')])))
    assert any("both claim revision 0003" in p for p in found)


def test_same_parent_different_numbers_is_caught():
    found = cm.problems(chain(("0001", None), ("0002", "0001"), ("0003", "0001")))
    assert any("two heads" in p for p in found)


def test_a_missing_parent_is_caught():
    found = cm.problems(chain(("0001", None), ("0003", "0002")))
    assert any("doesn't exist" in p for p in found)


def test_merge_migrations_are_refused():
    found = cm.problems(chain(("0001", None), ("0002", "0001"), ("0003", ("0001", "0002"))))
    assert any("merge migration" in p for p in found)


def test_file_name_and_revision_must_agree():
    found = cm.problems(cm.read({"0002_x.py": 'revision = "0003"\ndown_revision = "0001"\n',
                                 "0001_base.py": 'revision = "0001"\ndown_revision = None\n'}))
    assert any("file name says '0002'" in p for p in found)


def test_badly_named_and_incomplete_files_are_caught():
    found = cm.problems(cm.read({"add_things.py": 'revision = "0002"\n', "0001_base.py": "x = 1\n",
                                 "0003_y.py": 'revision = "0003"\n'}))
    assert any("NNNN_short_description" in p for p in found)
    assert any("no revision" in p for p in found)
    assert any("no down_revision" in p for p in found)


def test_two_baselines_are_caught():
    found = cm.problems(chain(("0001", None), ("0002", None)))
    assert any("Exactly one migration" in p for p in found)


def test_numbers_must_not_skip():
    found = cm.problems(chain(("0001", None), ("0005", "0001")))
    assert any("expected 0002" in p for p in found)


def test_a_branch_behind_main_is_told_to_renumber():
    main = chain(("0001", None), ("0002", "0001"), ("0003", "0002"))
    branch = [*chain(("0001", None), ("0002", "0001")), cm.Migration("0003_mine.py", "0003", "0002")]
    found = cm.problems_against_base(branch, main, "origin/main")
    assert len(found) == 1 and "rename it to 0004_" in found[0] and 'down_revision = "0003"' in found[0]


def test_a_branch_ahead_of_main_passes():
    main = chain(("0001", None), ("0002", "0001"))
    branch = chain(("0001", None), ("0002", "0001"), ("0003", "0002"))
    assert cm.problems_against_base(branch, main, "origin/main") == []


def test_the_command_line():
    run = subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "check_migrations.py")],
                         capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "Migrations OK" in run.stdout
    nxt = subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "check_migrations.py"), "--next"],
                         capture_output=True, text=True, check=True)
    assert nxt.stdout.strip().isdigit()


def test_base_ref_against_head():
    assert cm.main(["--base", "HEAD"]) == 0  # the tests run in a git checkout (CI's and yours)


def test_main_reports_problems(monkeypatch, capsys):
    files = dict([mig("0001", None), mig("0002", "0001", "a"), mig("0002", "0001", "b")])
    monkeypatch.setattr(cm, "working_tree", lambda: files)
    assert cm.main([]) == 1
    assert "both claim revision 0002" in capsys.readouterr().out
