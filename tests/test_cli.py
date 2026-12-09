"""The commands a maintainer runs by hand start and finish without a network."""

from qlp import cli
from qlp.layout import REPO_ROOT


def test_ai_settings_print():
    assert cli.main(["ai"]) == 0


def test_lint_prose_passes_on_the_readme():
    assert cli.main(["lint-prose", str(REPO_ROOT / "README.md")]) == 0


def test_codeowners_follows_the_family_owners():
    from qlp.docs import CODEOWNERS, codeowners
    assert CODEOWNERS.read_text() == codeowners()


def test_the_access_report_changes_only_when_a_result_changes():
    from qlp.access import _results
    a = "| Area | Channel | Method | Result | Detail | Seconds |\n|:--|:--|:--|:--|:--|--:|\n| git | lore | git | ok | fine | 1.2 |\n"
    assert _results(a) == [("git", "lore", "ok")]
    assert _results(a.replace("1.2", "3.4").replace("fine", "slow")) == _results(a)
    assert _results(a.replace("| ok |", "| challenge |")) != _results(a)
