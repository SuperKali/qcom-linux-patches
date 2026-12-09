import subprocess as sp

from qlp.publish import branches


def _git(cwd, *a):
    return sp.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_the_checkout_goes_back_to_where_the_run_started(tmp_path, monkeypatch):
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    (work / "a").write_text("main\n")
    _git(work, "add", "."), _git(work, "commit", "-qm", "main"), _git(work, "push", "-q", "origin", "HEAD:main")
    _git(work, "switch", "-qc", "feature")
    (work / ".github").mkdir()
    (work / ".github" / "action.yml").write_text("x\n")
    _git(work, "add", "."), _git(work, "commit", "-qm", "action")
    started = _git(work, "rev-parse", "HEAD")
    monkeypatch.setattr(branches, "REPO_ROOT", work)
    monkeypatch.setenv("CI", "true")
    branches.fetch_main(str(origin))
    with branches.home():
        branches.start("bot/f-housekeeping", {work / "families" / "f" / "x.patch": b"p\n"})
        assert not (work / ".github" / "action.yml").exists()
    assert _git(work, "rev-parse", "HEAD") == started and _git(work, "branch", "--show-current") == "feature"
    assert (work / ".github" / "action.yml").exists() and not (work / "families").exists()
