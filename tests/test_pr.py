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
    saved = pr._snapshot([patch])
    pr._git("fetch", "-q", str(origin), "+refs/heads/main:refs/remotes/origin/main")
    pr._from_main("bot/f-edge", str(origin), saved)
    assert (work / "track.yml").read_text() == "v2\n" and patch.read_text() == "patch\n"
    assert _git(work, "rev-parse", "HEAD") == _git(work, "rev-parse", "refs/remotes/origin/main")


def _res():
    cands = [
        {"sha": "a" * 40, "status": "picked", "subject": "drm/msm/dp: fix HPD", "patch_file": "0101-a.patch", "reason": "r",
         "ai": {"risk": "medium"}, "review": {"verdict": "concern", "notes": ["check the lock"], "test": "t"}},
        {"sha": "b" * 40, "status": "picked", "subject": "iris: fix leak", "patch_file": "0102-b.patch", "reason": "r",
         "fixes": "0050-iris.patch"},
        {"sha": "c" * 40, "status": "skipped", "subject": "other", "patch_file": "", "reason": "r"},
    ]
    groups = [{"id": "topic-drm-msm-dp-111111", "key": "topic:drm/msm/dp|x", "shas": ["a" * 40], "title": "drm/msm/dp: fix HPD",
               "text": "HPD was lost on replug. The fix rereads the status.", "test": "replug HDMI twice", "risk": "medium",
               "described_by": "ai"},
              {"id": "fix-iris-222222", "key": "fix:bbbb", "shas": ["b" * 40], "title": "iris: fix leak", "text": "", "test": "",
               "risk": "", "described_by": "rules"}]
    return {"family": "f", "target": "edge", "source": "radxa", "repo": "https://github.com/radxa/kernel", "branch": "linux-7.3.6",
            "candidates": cands, "groups": groups}


def test_fix_groups_come_first_and_old_results_make_one_group():
    res = _res()
    assert [g["id"] for g in pr.groups_of(res)] == ["fix-iris-222222", "topic-drm-msm-dp-111111"]
    old = {**res, "groups": []}
    assert len(pr.groups_of(old)) == 1 and len(pr.groups_of(old)[0]["shas"]) == 2


def test_group_body_carries_the_refs_and_no_mentions():
    res = _res()
    text = pr.body(res, res["groups"][0], "https://log")
    assert text.startswith("HPD was lost on replug.") and "replug HDMI twice" in text and "check the lock" in text
    assert "<!-- qlp-group topic-drm-msm-dp-111111 refs=aaaaaaaaaaaa -->" in text
    assert "@" not in text and "0102-b.patch" not in text


def test_closing_a_pr_without_merging_skips_its_patches():
    from qlp import commands

    body = "x\n<!-- qlp-group fix-iris-222222 refs=bbbbbbbbbbbb,0501-foo.patch -->\n"
    pr_ = {"number": 7, "state": "closed", "merged_at": None, "labels": [], "body": body, "head": {"ref": "bot/f-edge/fix-iris"}}
    assert [c["ref"] for c in commands.rejected(pr_)] == ["bbbbbbbbbbbb", "0501-foo.patch"]
    assert commands.rejected({**pr_, "merged_at": "2026-12-08"}) == []
    assert commands.rejected({**pr_, "labels": [{"name": "superseded"}]}) == []
    others = [{"head": {"ref": "bot/f-vendor/x"}}, {"head": {"ref": "bot/f-edge"}}, pr_]
    assert len(commands.ours(others, "f", "edge")) == 2


def test_bump_body_says_what_moves_and_stays_draft_with_manual_work():
    res = {"family": "qcs6490", "target": "edge", "bump": {
        "to": "v7.3.8", "base": "tag:v7.3.1", "total": 120, "drop": ["0032-a.patch"], "refresh": {"0022-b.patch": "x"},
        "resolved": {"0060-c.patch": {"text": "y", "how": "AI", "notes": ["kept @foo"], "confidence": "medium"}},
        "manual": {"0074-d.patch": "conflicts in sound/soc/qcom/qdsp6/q6apm.c"}}}
    text = pr.bump_body(res, None)
    assert text.startswith("Moves edge from v7.3.1 to v7.3.8. 1 patch is dropped because the release carries it, 1 patch that applied with fuzz is refreshed and 1 patch is rebased.")
    assert "1 patch still fails on v7.3.8 and needs a hand" in text
    assert 'KERNELBRANCH=\\"tag:v7.3.8\\"' not in text and 'KERNELBRANCH="tag:v7.3.8"' in text
    assert "`0074-d.patch`" in text and "stays a draft" in text
    assert "@foo" not in text


def test_a_merged_bump_moves_the_base_until_armbian_catches_up(tmp_path, monkeypatch):
    from qlp import importer
    fam = tmp_path / "f"
    fam.mkdir()
    (fam / importer.LOCK_NAME).write_text("targets:\n  edge:\n    KERNELBRANCH: tag:v7.3.1\n  vendor:\n    KERNELBRANCH: branch:linux-7.0.11\n")
    monkeypatch.setattr(importer, "FAMILIES_DIR", tmp_path)
    assert importer.load_lock("f")["targets"]["edge"]["KERNELBRANCH"] == "tag:v7.3.1"
    (fam / importer.BASE_NAME).write_text("edge: tag:v7.3.8\nvendor: tag:v7.0.1\n")
    assert importer.load_lock("f")["targets"]["edge"]["KERNELBRANCH"] == "tag:v7.3.8"
    assert importer.load_lock("f")["targets"]["vendor"]["KERNELBRANCH"] == "branch:linux-7.0.11"
    assert importer.load_lock("f", raw=True)["targets"]["edge"]["KERNELBRANCH"] == "tag:v7.3.1"
    (fam / importer.LOCK_NAME).write_text("targets:\n  edge:\n    KERNELBRANCH: tag:v7.3.9\n")
    assert importer.load_lock("f")["targets"]["edge"]["KERNELBRANCH"] == "tag:v7.3.9"


def test_refresh_body_keeps_kernelbranch():
    res = {"family": "sc8280xp", "target": "edge", "bump": {
        "to": "v7.3.9", "base": "tag:v7.3.8", "kind": "refresh", "ref": "branch:linux-7.3.y", "total": 98,
        "drop": [], "refresh": {"0010-a.patch": "x"}, "resolved": {}, "manual": {}}}
    text = pr.bump_body(res, None)
    assert text.startswith("Refreshes edge for linux-7.3.y, now at v7.3.9. 1 patch that applied with fuzz is refreshed.")
    assert "KERNELBRANCH stays as it is" in text and "draft" not in text


def test_a_bump_reuses_what_its_open_branch_already_did(tmp_path, monkeypatch):
    from qlp import bump
    work = tmp_path / "work"
    arch = work / "families" / "f" / "targets" / "edge" / "archive"
    arch.mkdir(parents=True)
    _git(tmp_path, "init", "-q", "-b", "main", str(work))
    for n in ("0001-ai", "0002-hand", "0003-later", "0004-gone"):
        (arch / f"{n}.patch").write_text(f"{n} v1\n")
    _git(work, "add", "."), _git(work, "commit", "-qm", "series")
    _git(work, "switch", "-qc", "bump")
    (arch / "0001-ai.patch").write_text("0001-ai rebased by the bot\n")
    (arch / "0003-later.patch").write_text("0003-later rebased by the bot\n")
    (arch / "0004-gone.patch").unlink()
    sp.run(["git", "-c", "user.name=qlp[bot]", "-c", "user.email=b@b", "commit", "-qam", "bot"], cwd=work, check=True)
    (arch / "0002-hand.patch").write_text("0002-hand fixed\n")
    sp.run(["git", "-c", "user.name=SuperKali", "-c", "user.email=hello@superkali.me", "commit", "-qam", "fix"], cwd=work, check=True)
    _git(work, "switch", "-q", "main")
    (arch / "0003-later.patch").write_text("0003-later v2 on main\n")  # main moved after the branch was built: main wins
    (arch / "0005-new.patch").write_text("0005-new\n")  # added on main, not dropped by the branch
    _git(work, "add", "."), _git(work, "commit", "-qm", "main moves")
    monkeypatch.setattr(bump, "REPO_ROOT", work)
    monkeypatch.setattr(bump, "target_dir", lambda f, t: work / "families" / f / "targets" / t)
    kept, gone = bump.from_branch("f", "edge", ref="bump", main="main")
    assert kept == {"0001-ai.patch": {"text": "0001-ai rebased by the bot\n", "by": ""},
                    "0002-hand.patch": {"text": "0002-hand fixed\n", "by": "SuperKali <hello@superkali.me>"}}
    assert gone == {"0004-gone.patch"}


def test_a_reused_rebase_keeps_its_row_and_a_fix_by_hand_names_its_author(monkeypatch):
    old_body = "| Rebased | How | Confidence | Notes |\n|:--|:--|:--|:--|\n| `0018-x.patch` | AI | high | kept the new error paths |\n"
    res = {"family": "f", "target": "edge", "bump": {"to": "v7.3.8", "base": "tag:v7.3.1", "kind": "bump", "ref": "tag:v7.3.8",
           "drop": [], "refresh": {}, "manual": {}, "resolved": {
               "0018-x.patch": {"text": "a", "how": "previous run", "by": "", "notes": [], "confidence": "-"},
               "0046-y.patch": {"text": "b", "how": "by hand", "by": "SuperKali <hello@superkali.me>", "notes": [], "confidence": "-"}}}}
    seen = {}
    monkeypatch.setattr(pr, "_from_main", lambda *a: (_ for _ in ()).throw(StopIteration))
    try:
        pr._bump(res, "bot/f-edge/bump", {"number": 35, "body": old_body}, "url", None)
    except StopIteration:
        seen["body"] = pr.bump_body(res, None)
    assert "| `0018-x.patch` | AI | high | kept the new error paths |" in seen["body"]
    assert "| `0046-y.patch` | by hand | - | pushed to this branch by SuperKali |" in seen["body"]
