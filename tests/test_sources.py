"""Upstream sources: file tree merge, reconcile, watch, Fixes tags and maintainer commands."""


def test_filetree_merge_brings_upstream_changes_and_keeps_ours():
    from qlp.filetree import merge

    base = "a\nb\nc\nd\ne\nf\n"
    ours = "a\nb\nc\nd\ne\nf\nours\n"
    theirs = "a\nB\nc\nd\ne\nf\n"
    text, conflicts = merge(ours, base, theirs)
    assert conflicts == 0 and text == "a\nB\nc\nd\ne\nf\nours\n"
    _, conflicts = merge("a\nX\nc\nd\ne\nf\n", base, theirs)
    assert conflicts == 1


def test_reconcile_merge_keeps_both_sides_and_flags_overlap():
    from qlp.reconcile import _merge

    base = b"a\nb\nc\nd\ne\nf\ng\n"
    assert _merge(b"a\nB\nc\nd\ne\nf\ng\n", base, b"a\nb\nc\nd\ne\nf\nG\n") == b"a\nB\nc\nd\ne\nf\nG\n"
    assert _merge(b"a\nX\nc\nd\ne\nf\ng\n", base, b"a\nY\nc\nd\ne\nf\ng\n") is None


def test_watch_sees_newer_stable_major_and_vendor_branches():
    from qlp import watch

    assert watch.any_version(r"^linux-7\.3\.\d+$") == r"^linux-\d+\.\d+\.\d+$"
    assert watch.any_version(r"^qcom-v7\.3\.\d+-arduino$") == r"^qcom-v\d+\.\d+\.\d+-arduino$"
    probs, notes = watch.stable("tag:v7.3.1", ["v7.3", "v7.3.1", "v7.3.8", "v7.4-rc6", "v7.2.20"])
    assert probs == [] and "v7.3.8" in notes[0] and "7 releases behind" in notes[0]
    probs, _ = watch.stable("branch:linux-7.3.y", ["v7.3.8", "v7.4", "v7.4.1"])
    assert "Linux 7.4 is released" in probs[0]
    src = {"id": "radxa", "repo": "x", "branch_pattern": r"^linux-7\.3\.\d+$"}
    assert watch.vendor(src, "linux-7.3.6", ["linux-7.3.6", "linux-7.0.11"]) == []
    assert "linux-7.4.2" in watch.vendor(src, "linux-7.3.6", ["linux-7.3.6", "linux-7.4.2"])[0]
    assert watch.rocknix("7.2", "tag:v7.3.7") and not watch.rocknix("7.3.2", "tag:v7.3.7")


def test_fixes_tag_parsing():
    from qlp.fixes import FIXES

    body = 'drm/msm: fix it\n\nFixes: 0123456789ab ("drm/msm/dp: add the thing")\nSigned-off-by: x\n'
    assert FIXES.findall(body) == [("0123456789ab", "drm/msm/dp: add the thing")]


def test_maintainer_commands_become_decisions(tmp_path, monkeypatch):
    from qlp import commands
    from qlp.track import Candidate, _ignored

    monkeypatch.setattr(commands, "decisions_path", lambda fam, tgt: tmp_path / f"{fam}-{tgt}.yaml")
    a = Candidate(sha="abcdef1234567890" * 2 + "abcdef12", subject="drm/msm: x", author="", paths=[])
    b = Candidate(sha="1" * 40, subject="arm64: y", author="", paths=[], upstream_file="0517-y.patch")
    cmds = [{"action": "skip", "ref": "abcdef1", "reason": "not for us", "by": "o", "pr": 2},
            {"action": "take", "ref": "0517-y.patch", "reason": "", "by": "o", "pr": 2},
            {"action": "skip", "ref": "nothing", "reason": "", "by": "o", "pr": 2}]
    assert commands.apply("f", "edge", [a, b], cmds)
    data = commands.load("f", "edge")
    assert _ignored(a, "edge", data["ignore"]) == "not for us"
    assert _ignored(b, "edge", data["take"]).startswith("/take by o")
    assert not commands.apply("f", "edge", [a, b], cmds[:2])  # already recorded
    assert commands.COMMAND.findall("thanks\n/skip abc1234 old\n") == [("skip", "abc1234", "old")]


def test_a_revert_of_an_earlier_version_is_not_about_our_patch(monkeypatch):
    from qlp import fixes
    norm = str.lower
    monkeypatch.setattr(fixes, "_sync", lambda r: None)
    monkeypatch.setattr(fixes, "our_patches", lambda f, t, n: ({"media: iris: add gen2": "0140.patch", "other": "0200.patch"},
                                                               {"a9ff61527805": "0140.patch"}))
    log = ["revert0000000\x1fRevert \"media: iris: Add Gen2\"\x1fFixes: 412a2e5955e0 (\"media: iris: Add Gen2\")\n",
           "fixnew000000\x1fmedia: iris: fix new\x1fFixes: a9ff61527805 (\"media: iris: Add Gen2\")\n",
           "fixother0000\x1fother: fix\x1fFixes: 123456789abc (\"other\")\n"]
    monkeypatch.setattr(fixes, "git", lambda *a, **k: "\x1e".join(log))
    found = fixes.find("f", "edge", "v7.3", norm, set())
    assert found == [("fixnew000000", "media: iris: fix new", "0140.patch"), ("fixother0000", "other: fix", "0200.patch")]
