import json
import subprocess as sp

from qlp import pr
from qlp.publish import branches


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
    monkeypatch.setattr(branches, "REPO_ROOT", work)
    monkeypatch.setenv("CI", "true")
    saved = pr._snapshot([patch])
    branches.fetch_main(str(origin))
    branches.start("bot/f-edge", saved)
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
    pr_ = {"number": 7, "state": "closed", "merged_at": None, "labels": [], "body": body, "head": {"ref": "bot/f-edge/fix-iris"},
           "user": {"type": "Bot"}}
    assert [c["ref"] for c in commands.rejected(pr_)] == ["bbbbbbbbbbbb", "0501-foo.patch"]
    assert commands.rejected({**pr_, "merged_at": "2026-12-08"}) == []
    assert commands.rejected({**pr_, "labels": [{"name": "superseded"}]}) == []
    bot = {"type": "Bot"}
    others = [{"head": {"ref": "bot/f-vendor/x"}, "user": bot}, {"head": {"ref": "bot/f-edge"}, "user": bot}, pr_,
              {"head": {"ref": "bot/f-edge/fake"}, "user": {"type": "User"}}]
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



def test_base_yaml_can_move_a_pinned_tag_to_the_stable_branch(tmp_path, monkeypatch):
    from qlp import importer
    fam = tmp_path / "f"
    fam.mkdir()
    monkeypatch.setattr(importer, "FAMILIES_DIR", tmp_path)
    (fam / importer.LOCK_NAME).write_text("targets:\n  edge:\n    KERNELBRANCH: tag:v7.3.1\n")
    (fam / importer.BASE_NAME).write_text("edge: branch:linux-7.3.y\n")
    assert importer.load_lock("f")["targets"]["edge"]["KERNELBRANCH"] == "branch:linux-7.3.y"
    (fam / importer.LOCK_NAME).write_text("targets:\n  edge:\n    KERNELBRANCH: tag:v7.4.1\n")
    assert importer.load_lock("f")["targets"]["edge"]["KERNELBRANCH"] == "tag:v7.4.1"
    (fam / importer.LOCK_NAME).write_text("targets:\n  edge:\n    KERNELBRANCH: branch:linux-7.3.y\n")
    assert importer.ahead("f", importer.load_lock("f", raw=True)) == {}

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


def test_a_pull_request_closes_only_when_its_patches_are_settled():
    pr_body = "<!-- qlp-group series-x-111111 refs=aaaaaaaaaaaa,bbbbbbbbbbbb -->"
    res = lambda a, b: {"candidates": [{"sha": "a" * 40, "status": a}, {"sha": "b" * 40, "status": b}]}  # noqa: E731
    assert pr.close_reason({"body": pr_body}, res("pending", "carried")) is None
    assert pr.close_reason({"body": pr_body}, res("conflict", "picked")) is None
    assert pr.close_reason({"body": pr_body}, res("carried", "carried")) == "Landed on main."
    assert pr.close_reason({"body": pr_body}, res("skipped", "ignored")).startswith("Its patches are skipped")
    assert pr.close_reason({"body": pr_body}, {"candidates": []}) == "Upstream no longer has these commits."
    assert pr.close_reason({"body": pr_body}, res("picked", "carried")) == "Its patches moved to another pull request."
    assert pr.close_reason({"body": "no marker"}, res("carried", "carried")) is None


def test_the_bot_rewrites_only_its_block_of_the_text():
    from qlp.publish import bodies
    first = bodies.merge(None, "bot text v1", {"title": "t", "labels": ["bot"], "draft": False, "proposal": "p1"})
    edited = "My note above.\n\n" + first + "\nMy note below.\n"
    again = bodies.merge(edited, "bot text v2", {"title": "t", "labels": ["bot"], "draft": False, "proposal": "p2"})
    assert again.startswith("My note above.") and again.rstrip().endswith("My note below.")
    assert "bot text v2" in again and "bot text v1" not in again
    assert bodies.state_of(again)["proposal"] == "p2"
    assert bodies.state_of(bodies.with_state(again, proposal="p3"))["proposal"] == "p3"
    assert bodies.merge("old text without markers", "new", {}).startswith(bodies.BEGIN)


def test_a_branch_with_a_commit_from_a_person_is_never_pushed_over(tmp_path, monkeypatch):
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    (work / "a.txt").write_text("main\n")
    _git(work, "add", "."), _git(work, "commit", "-qm", "main"), _git(work, "push", "-q", "origin", "HEAD:main")
    bot = ["-c", "user.name=qlp[bot]", "-c", "user.email=b@b"]
    _git(work, "switch", "-qc", "bot/f-edge/x")
    (work / "a.txt").write_text("bot v1\n")
    sp.run(["git", *bot, "commit", "-qam", "bot v1"], cwd=work, check=True)
    (work / "b.txt").write_text("fix\n")
    sp.run(["git", "-c", "user.name=Someone", "-c", "user.email=s@s", "add", "b.txt"], cwd=work, check=True)
    sp.run(["git", "-c", "user.name=Someone", "-c", "user.email=s@s", "commit", "-qm", "fix"], cwd=work, check=True)
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/bot/f-edge/x")
    pushed = _git(work, "rev-parse", "HEAD")
    _git(work, "switch", "-q", "main")
    monkeypatch.setattr(branches, "REPO_ROOT", work)
    monkeypatch.setenv("CI", "true")
    branches.fetch_main(str(origin))
    branches.start("bot/f-edge/x", {})
    (work / "a.txt").write_text("bot v2\n")
    sp.run(["git", *bot, "commit", "-qam", "bot v2"], cwd=work, check=True)
    assert branches.push("bot/f-edge/x", str(origin), True) == ("held", ["Someone"])
    assert _git(tmp_path, "--git-dir", str(origin), "rev-parse", "refs/heads/bot/f-edge/x") == pushed


def test_a_bot_branch_is_pushed_only_when_its_proposal_changes(tmp_path, monkeypatch):
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    (work / "a.txt").write_text("main\n")
    _git(work, "add", "."), _git(work, "commit", "-qm", "main"), _git(work, "push", "-q", "origin", "HEAD:main")
    monkeypatch.setattr(branches, "REPO_ROOT", work)
    monkeypatch.setenv("CI", "true")
    bot = ["-c", "user.name=qlp[bot]", "-c", "user.email=b@b"]
    branches.fetch_main(str(origin))
    for expect in ("pushed", "same"):
        branches.start("bot/f-edge/y", {work / "a.txt": b"bot\n"})
        sp.run(["git", *bot, "commit", "-qam", "bot"], cwd=work, check=True)
        assert branches.push("bot/f-edge/y", str(origin), True)[0] == expect


def test_only_an_owner_closing_a_pull_request_skips_its_patches(monkeypatch):
    from qlp import commands
    body = "<!-- qlp-group fix-x-1 refs=aaaaaaaaaaaa -->"
    closed = {"number": 9, "state": "closed", "merged_at": None, "labels": [], "body": body,
              "head": {"ref": "bot/f-edge/fix-x"}, "user": {"type": "Bot"}}
    closer = {"login": "someone"}

    def api(path):
        if "/pulls?" in path:
            return [closed]
        if path.endswith("/comments?per_page=100"):
            return []
        return {"closed_by": closer}

    monkeypatch.setattr(commands, "_api", api)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_REPOSITORY_OWNER", "Owner")
    assert commands.read("f", "edge") == []
    closer["login"] = "owner"
    assert [c["ref"] for c in commands.read("f", "edge")] == ["aaaaaaaaaaaa"]


def test_bump_body_lists_the_patches_the_review_flagged():
    res = {"family": "qrb2210", "target": "edge", "bump": {
        "to": "v7.3.8", "base": "tag:v7.3.1", "total": 47, "drop": [], "refresh": {"0047-a.patch": "x"},
        "resolved": {"0046-b.patch": {"text": "y", "how": "by hand", "notes": [], "confidence": "-"}}, "manual": {},
        "review": {"0047-a.patch": {"verdict": "ok", "notes": []},
                   "0046-b.patch": {"verdict": "concern", "notes": ["apr_dev_release can run before remove"]}}}}
    text = pr.bump_body(res, None)
    assert "against the release changes: 1 ok, 1 to check:" in text
    assert "- `0046-b.patch`, concern: apr_dev_release can run before remove" in text


def test_pr_body_escapes_untrusted_subjects():
    assert pr._esc("a|b @someone <script>") == "a\\|b &#64;someone &lt;script&gt;"
    res = {"family": "qcs6490", "target": "edge", "branch": "linux-7.3.6", "repo": "https://github.com/radxa/kernel.git",
           "source": "radxa", "candidates": [
               {"sha": "a" * 40, "subject": "x: y @dev", "status": "picked", "reason": "touches x", "patch_file": "0119-x.patch",
                "conflicts": []},
               {"sha": "b" * 40, "subject": "z", "status": "conflict", "reason": "", "patch_file": "", "conflicts": ["f.c"]}]}
    text = pr.body(res, pr.groups_of(res)[0], "https://paste.superkali.me/abc")
    assert "@dev" not in text and "x: y &#64;dev" in text and "Full log: https://paste.superkali.me/abc" in text


def test_qlp_pr_refuses_a_result_of_another_schema(tmp_path, monkeypatch):
    from qlp import status

    seen = []
    monkeypatch.setattr(status, "update", lambda res, log_url, prs: seen.append(res))
    path = tmp_path / "track.json"
    path.write_text(json.dumps({"schema": 1, "family": "f", "target": "edge", "candidates": []}))
    assert pr.open_or_update(str(path), None, "url") == []
    assert seen and "schema 1" in seen[0]["crashed"]


def test_bump_body_names_what_the_release_removed():
    res = {"family": "f", "target": "edge", "bump": {
        "base": "tag:v7.3.1", "to": "v7.3.8", "ref": "tag:v7.3.8", "kind": "bump", "drop": [], "refresh": {}, "resolved": {},
        "manual": {}, "removed": [{"patch": "0015-dts.patch", "token": "qcom/vpu/vpu20_p1_gen2_s6.mbn", "was": "drivers/vpu.c"}]}}
    text = pr.bump_body(res, None)
    assert "v7.3.8 removed what this patch still uses" in text
    assert "- `0015-dts.patch`: `qcom/vpu/vpu20_p1_gen2_s6.mbn` (was in `drivers/vpu.c`)" in text


def test_status_and_pr_bodies_stay_short():
    from qlp import pr, status

    long = "Mainline fixed the same probe failure the other way. " + "x " * 400
    cands = [{"sha": f"{i:040x}", "subject": f"s{i}", "status": "waits" if i % 2 else "conflict", "reason": long}
             for i in range(90)] + [{"sha": f"{i:040x}", "subject": "k", "status": "skipped", "reason": long} for i in range(300)]
    res = {"family": "qcs6490", "target": "edge", "candidates": cands, "repo": "https://github.com/radxa/kernel",
           "waiting": [f"t{i}" for i in range(20)]}
    text = status.render(res, None, None, [])
    assert len(text) < 60000 and "45 conflict, 45 waits" in text and "x " * 40 not in text
    assert pr.brief([long, "second"]) == "Mainline fixed the same probe failure the other way. (+1 more in the log)"
    assert pr.brief(["a" * 300]) == "a" * 160 + " ... (more in the log)" and pr.brief(["short."]) == "short."
    assert pr.whole_sentences("First one. " + "word " * 90) == "First one."
    assert pr.whole_sentences("Fix the probe failure. Does this also fix suspend") == "Fix the probe failure. Does this also fix suspend"


def _fake_gh(monkeypatch, answers):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        rc, out, err = answers.pop(0)
        return sp.CompletedProcess(cmd, rc, out, err)

    monkeypatch.setattr(pr.subprocess, "run", run)
    monkeypatch.setattr(pr.time, "sleep", lambda s: None)
    return calls


def test_gh_asks_again_after_a_passing_github_error(monkeypatch):
    calls = _fake_gh(monkeypatch, [(1, "", "GraphQL: Something went wrong while executing your query"),
                                   (0, "https://github.com/o/r/pull/7\n", "")])
    assert pr._gh("pr", "create", "--head", "b") == "https://github.com/o/r/pull/7"
    assert len(calls) == 2


def test_a_create_that_landed_before_the_error_is_not_opened_twice(monkeypatch):
    _fake_gh(monkeypatch, [(1, "", "GraphQL: Something went wrong"),
                           (1, "", 'a pull request for branch "b" into branch "main" already exists:\nhttps://github.com/o/r/pull/8')])
    assert pr._gh("pr", "create", "--head", "b") == "https://github.com/o/r/pull/8"


def test_gh_does_not_repeat_a_real_refusal(monkeypatch):
    calls = _fake_gh(monkeypatch, [(1, "", "could not add label: 'x' not found")])
    try:
        pr._gh("pr", "create", "--head", "b")
        raise AssertionError("expected a failure")
    except RuntimeError as e:
        assert "not found" in str(e)
    assert len(calls) == 1


def test_the_status_issue_is_written_before_a_refused_pull_request_fails_the_step(tmp_path, monkeypatch):
    from qlp import status
    from qlp.model import SCHEMA
    f = tmp_path / "track.json"
    f.write_text(json.dumps({"family": "f", "target": "edge", "schema": SCHEMA}))
    seen = {}

    def publish(res, log_url, push_url):
        res["pr_failed"] = ["bot/f-edge/series-x"]
        return ["#9 opened"]

    monkeypatch.setattr(pr, "_pull_requests", publish)
    monkeypatch.setattr(status, "update", lambda res, url, prs: seen.setdefault("prs", prs))
    try:
        pr.open_or_update(str(f), None, "url")
        raise AssertionError("expected a failure")
    except RuntimeError as e:
        assert "series-x" in str(e)
    assert seen["prs"] == ["#9 opened"]


def test_an_old_pull_request_stays_open_when_its_replacement_was_refused(tmp_path, monkeypatch):
    res = {"family": "f", "target": "edge", "candidates": [{"sha": "a" * 40, "status": "picked"}]}
    closed = []
    monkeypatch.setattr(pr, "groups_of", lambda r: [{"id": "series-new", "key": "k", "shas": ["a" * 40], "title": "new"}])
    monkeypatch.setattr(pr, "target_dir", lambda f, t: tmp_path)
    monkeypatch.setattr(pr, "_file", lambda c, a: tmp_path / "0001-a.patch")
    monkeypatch.setattr(pr, "_git", lambda *a: "")
    monkeypatch.setattr(branches, "fetch_main", lambda url: None)
    monkeypatch.setattr(pr, "_open", lambda f, t: {"bot/f-edge/series-old": {"number": 5, "body": ""}})
    monkeypatch.setattr(pr, "_one", lambda *a: (_ for _ in ()).throw(RuntimeError("gh pr create: Something went wrong")))
    monkeypatch.setattr(pr, "_bump", lambda *a: None)
    monkeypatch.setattr(pr, "_housekeeping", lambda *a: None)
    monkeypatch.setattr(pr, "close_reason", lambda p, r, w: "Its patches moved to another pull request.")
    monkeypatch.setattr(pr, "_close", lambda num, why: closed.append(num))
    pr._pull_requests(res, None, "url")
    assert res["pr_failed"] == ["bot/f-edge/series-new"]
    assert closed == []


def test_a_shallow_checkout_does_not_mistake_main_history_for_people(tmp_path, monkeypatch):
    origin, seed, work = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(seed))
    human = ["-c", "user.name=SuperKali", "-c", "user.email=hello@superkali.me"]
    bot = ["-c", "user.name=bot[bot]", "-c", "user.email=bot@users.noreply.github.com"]
    for n in ("a", "b"):
        (seed / n).write_text(n)
        sp.run(["git", *human, "add", n], cwd=seed, check=True)
        sp.run(["git", *human, "commit", "-qm", n], cwd=seed, check=True)
    _git(seed, "push", "-q", "origin", "main")
    _git(seed, "switch", "-q", "-c", "bot/x")
    (seed / "p").write_text("patch")
    sp.run(["git", *bot, "add", "p"], cwd=seed, check=True)
    sp.run(["git", *bot, "commit", "-qm", "bot pick"], cwd=seed, check=True)
    _git(seed, "push", "-q", "origin", "bot/x")
    _git(seed, "switch", "-q", "main")
    (seed / "c").write_text("c")
    sp.run(["git", *human, "add", "c"], cwd=seed, check=True)
    sp.run(["git", *human, "commit", "-qm", "c"], cwd=seed, check=True)
    _git(seed, "push", "-q", "origin", "main")
    _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{origin}", str(work))  # what actions/checkout gives
    monkeypatch.setattr(branches, "REPO_ROOT", work)
    branches.fetch_main(f"file://{origin}")
    assert branches.fetch("bot/x", f"file://{origin}")
    assert branches.people("bot/x") == []


def test_patches_moved_to_a_group_held_by_the_cap_keep_their_pull_request():
    pr_body = "<!-- qlp-group series-x-111111 refs=aaaaaaaaaaaa -->"
    res = {"candidates": [{"sha": "a" * 40, "status": "picked"}]}
    assert pr.close_reason({"body": pr_body}, res, {"a" * 40}) is None
    assert pr.close_reason({"body": pr_body}, res, {"b" * 40}) == "Its patches moved to another pull request."
