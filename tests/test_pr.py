import subprocess as sp

from qlp import pr


def _git(cwd, *a):
    return sp.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_credentials_never_reach_the_log():
    assert pr._hide("git push https://x-access-token:ghs_abc@github.com/o/r.git x") == "git push https://***@github.com/o/r.git x"


def test_bot_branch_starts_from_main_as_it_is_now(tmp_path, monkeypatch):
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    (work / "track.yml").write_text("v1\n")
    _git(work, "add", "."), _git(work, "commit", "-qm", "v1"), _git(work, "push", "-q", "origin", "HEAD:main")
    old = _git(work, "rev-parse", "HEAD")
    (work / "track.yml").write_text("v2\n")
    _git(work, "commit", "-qam", "v2"), _git(work, "push", "-q", "origin", "HEAD:main")
    _git(work, "checkout", "-q", old)  # the run checked out main before it moved
    patch = work / "families" / "f" / "0001-x.patch"
    patch.parent.mkdir(parents=True)
    patch.write_text("patch\n")
    monkeypatch.setattr(pr, "REPO_ROOT", work)
    monkeypatch.setenv("CI", "true")
    pr._on_latest_main("bot/f-edge", str(origin), [patch])
    assert (work / "track.yml").read_text() == "v2\n" and patch.read_text() == "patch\n"
    assert _git(work, "rev-parse", "HEAD") == _git(work, "rev-parse", "refs/remotes/origin/main")
