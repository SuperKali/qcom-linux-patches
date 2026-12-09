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


def test_export_asks_for_the_new_base_only_while_armbian_lacks_it(tmp_path, monkeypatch):
    from qlp import importer, log

    conf = tmp_path / "config/sources/families/f.conf"
    conf.parent.mkdir(parents=True)
    lock = {"family_conf": "config/sources/families/f.conf", "targets": {"edge": {"KERNELBRANCH": "tag:v7.3.1"}}}
    warned = []
    monkeypatch.setattr(cli, "_families", lambda arg: ["f"])
    monkeypatch.setattr(cli, "export_family", lambda fam, dest: [])
    monkeypatch.setattr(cli, "load_lock", lambda fam, raw=False: lock)
    monkeypatch.setattr(importer, "load_base", lambda fam: {"edge": "tag:v7.3.8"})
    monkeypatch.setattr(log, "warn", lambda msg, **k: warned.append(msg))
    for branch in ("tag:v7.3.1", "tag:v7.3.8"):
        conf.write_text(f'case $BRANCH in\n\tedge)\n\t\tdeclare -g KERNELBRANCH="{branch}"\n\t\t;;\nesac\n')
        assert cli.main(["export", "--dest", str(tmp_path)]) == 0
    assert len(warned) == 1 and 'set KERNELBRANCH="tag:v7.3.8" for edge (now tag:v7.3.1)' in warned[0]
