import json
import subprocess as sp

from qlp import edit


def _git(cwd, *args):
    return sp.run(["git", "-c", "user.name=A", "-c", "user.email=a@a", *args], cwd=cwd, check=True,
                  capture_output=True, text=True).stdout.strip()


def test_save_writes_back_changed_new_and_dropped_commits(tmp_path, monkeypatch):
    cache, archive = tmp_path / "cache", tmp_path / "archive"
    work = cache / "work" / "edit-f-edge"
    work.mkdir(parents=True), archive.mkdir()
    _git(work, "init", "-q")
    (work / "a.c").write_text("base\n")
    _git(work, "add", "."), _git(work, "commit", "-qm", "base")
    base = _git(work, "rev-parse", "HEAD")
    for name, line in (("0001-one.patch", "one"), ("0002-two.patch", "two")):
        (work / "a.c").write_text((work / "a.c").read_text() + line + "\n")
        _git(work, "commit", "-qam", f"x: {line}")
        _git(work, "notes", "--ref", edit.notes("f", "edge"), "add", "-m", name, "HEAD")
        (archive / name).write_text("old\n")
    (archive / "0003-gone.patch").write_text("old\n")
    (work / "b.c").write_text("new\n")
    _git(work, "add", "b.c"), _git(work, "commit", "-qm", "y: add b")
    (cache / "work" / "edit-f-edge.json").write_text(json.dumps({"base": base, "failed": []}))
    monkeypatch.setattr(edit, "CACHE", cache)
    monkeypatch.setattr(edit, "target_dir", lambda f, t: tmp_path)
    monkeypatch.setattr(edit, "load_family", lambda f: {"targets": {"edge": {"numbering": {"mine": [700, 799]}}}})
    out = edit.save("f", "edge")
    assert out == {"written": ["0001-one.patch", "0002-two.patch"], "added": ["0700-y-add-b.patch"],
                   "removed": ["0003-gone.patch"]}
    assert (archive / "0700-y-add-b.patch").read_text().startswith("From 0000000000000000000000000000000000000000")
    assert edit.save("f", "edge") == {"written": [], "added": [], "removed": []}
    assert json.loads((cache / "work" / "edit-f-edge.json").read_text())["head"] == _git(work, "rev-parse", "HEAD")
    (work / "c.c").write_text("unsaved\n")
    _git(work, "add", "c.c"), _git(work, "commit", "-qm", "z: unsaved")
    try:
        edit.edit("f", "edge")
        raise AssertionError("edit dropped unsaved commits")
    except RuntimeError as e:
        assert "qlp save has not written" in str(e)


def test_a_patch_without_a_date_header_keeps_having_none():
    from qlp.bump import keep_dateless

    text = "From 0000 Mon Sep 17 00:00:00 2001\nFrom: A <a@a>\nDate: Wed, 9 Dec 2026 11:03:27 +0000\nSubject: x\n\nbody\nDate: in body\n"
    assert keep_dateless(text, True) == text
    out = keep_dateless(text, False)
    assert "Date: Wed" not in out and "Date: in body" in out
