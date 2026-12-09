"""The commands a maintainer runs by hand start and finish without a network."""

from qlp import cli
from qlp.layout import REPO_ROOT


def test_ai_settings_print():
    assert cli.main(["ai"]) == 0


def test_lint_prose_passes_on_the_readme():
    assert cli.main(["lint-prose", str(REPO_ROOT / "README.md")]) == 0
