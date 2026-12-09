"""Tracker helpers and PR body, no network."""

import json

from qlp.pr import _esc, body
from qlp.track import Candidate, _ignored, _version_key, norm_subject


def test_norm_subject_strips_vendor_prefixes():
    assert norm_subject("FROMLIST: [PATCH v3 2/5] drm/msm/dp:  Fix HPD") == "drm/msm/dp: fix hpd"
    assert norm_subject("UPSTREAM: BACKPORT: clk: qcom: x") == "clk: qcom: x"


def test_version_key_orders_branches():
    names = ["linux-7.3.10", "linux-7.3.6", "linux-7.3.9"]
    assert sorted(names, key=_version_key)[-1] == "linux-7.3.10"


def test_decisions_match_sha_subject_and_target():
    c = Candidate(sha="abcdef1234567890", subject="drm/msm: fix x", author="a", paths=[])
    assert _ignored(c, "edge", [{"sha": "abcdef12", "reason": "breaks DP"}]) == "breaks DP"
    assert _ignored(c, "edge", [{"subject": "DRM/MSM: Fix X"}]) == "ignored"
    assert _ignored(c, "edge", [{"subject": "drm/msm: fix x", "target": "vendor"}]) is None


def test_pr_body_escapes_untrusted_subjects():
    assert _esc("a|b @someone <script>") == "a\\|b &#64;someone &lt;script&gt;"
    res = {"family": "qcs6490", "target": "edge", "branch": "linux-7.3.6", "repo": "https://github.com/radxa/kernel.git",
           "source": "radxa", "candidates": [
               {"sha": "a" * 40, "subject": "x: y @dev", "status": "picked", "reason": "touches x", "patch_file": "0119-x.patch",
                "conflicts": []},
               {"sha": "b" * 40, "subject": "z", "status": "conflict", "reason": "", "patch_file": "", "conflicts": ["f.c"]}]}
    from qlp.pr import groups_of

    text = body(res, groups_of(res)[0], "https://paste.superkali.me/abc")
    assert "@dev" not in text and "x: y &#64;dev" in text and "Full log: https://paste.superkali.me/abc" in text


def test_change_id_ignores_context_signature_and_blank_lines():
    from qlp.patchdir import change_id

    a = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,3 +1,3 @@\n ctx\n-old\n+new\n"
    b = "Subject: x\n\n---\ndiff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -10,3 +10,3 @@\n other\n-old\n+new\n\n-- \nArmbian\n"
    assert change_id(a) == change_id(b) != change_id(a.replace("+new", "+newer"))


def test_rocknix_release_is_read_from_the_device_case():
    from qlp.patchdir import _tag, rocknix_release

    mk = 'case ${DEVICE} in\n  S922X)\n    PKG_VERSION="7.3.7"\n    ;;\n  AMD64|SM8650|SM8750)\n    PKG_VERSION="7.2"\n    ;;\nesac\n'
    assert rocknix_release(mk, "SM8750") == "7.2" and rocknix_release(mk, "S922X") == "7.3.7" and rocknix_release(mk, "RK3588") is None
    assert _tag("7.2") == "v7.2" and _tag("7.3.7") == "v7.3.7"


def test_filetree_merge_brings_upstream_changes_and_keeps_ours():
    from qlp.filetree import merge

    base = "a\nb\nc\nd\ne\nf\n"
    ours = "a\nb\nc\nd\ne\nf\nours\n"
    theirs = "a\nB\nc\nd\ne\nf\n"
    text, conflicts = merge(ours, base, theirs)
    assert conflicts == 0 and text == "a\nB\nc\nd\ne\nf\nours\n"
    _, conflicts = merge("a\nX\nc\nd\ne\nf\n", base, theirs)
    assert conflicts == 1


def test_change_id_ignores_bullets_in_the_commit_message():
    from qlp.patchdir import change_id

    diff = "diff --git a/x b/x\nindex 1..2 100644\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new\n"
    ours = "From 0000 Mon Sep 17\nSubject: x\n\n- fixed this\n- and that\n---\n x | 2 +-\n\n" + diff.replace("1..2", "111111111111..222222222222") + "-- \nArmbian\n"
    assert change_id(ours) == change_id(diff)


def test_folded_subjects_are_read_whole(tmp_path, monkeypatch):
    from qlp import track

    arch = tmp_path / "families" / "f" / "targets" / "edge" / "archive"
    arch.mkdir(parents=True)
    (arch / "0001-x.patch").write_text("From 0000 Mon Sep 17 00:00:00 2001\nSubject: [PATCH] drm/msm/dp: a long subject\n that goes on\n\n"
                                      "---\ndiff --git a/x b/x\n")
    monkeypatch.setattr(track, "target_dir", lambda f, t: arch.parent)
    keys = track.our_series("f", "edge")
    assert "drm/msm/dp: a long subject that goes on" in keys["subjects"]


def test_status_fingerprint_ignores_counts_and_follows_items():
    from qlp.status import fingerprint, render

    a = {"family": "f", "target": "edge", "problems": ["the AI answered none of the 12 commits"], "candidates": []}
    b = {**a, "problems": ["the AI answered none of the 30 commits"]}
    assert fingerprint(a) == fingerprint(b)
    c = {**a, "candidates": [{"sha": "a" * 40, "status": "maybe", "subject": "s", "reason": "r"}]}
    assert fingerprint(a) != fingerprint(c)
    text = render(c, "https://log", None, [])
    assert "1 item needs your call" in text and "qlp-status" in text and "@" not in text.split("<!--")[0]


def test_first_free_number_stays_in_the_source_range(tmp_path):
    from qlp.track import _first_free

    for n in (5, 120, 304):
        (tmp_path / f"{n:04d}-x.patch").write_text("x")
    assert _first_free(tmp_path, 100, 299, set()) == 121
    assert _first_free(tmp_path, 100, 299, {121}) == 122
    assert _first_free(tmp_path, 300, 304, set()) is None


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


def test_fixes_tag_parsing():
    from qlp.fixes import FIXES

    body = 'drm/msm: fix it\n\nFixes: 0123456789ab ("drm/msm/dp: add the thing")\nSigned-off-by: x\n'
    assert FIXES.findall(body) == [("0123456789ab", "drm/msm/dp: add the thing")]


def test_message_lines_starting_with_from_are_escaped():
    from qlp.track import mbox_safe

    text = ("From 0000000000000000000000000000000000000000 Mon Sep 17 00:00:00 2001\nSubject: [PATCH] x\n\n"
            "From observation, the block\nkeeps state.\n---\n a.c | 1 +\n\ndiff --git a/a.c b/a.c\n+From here\n")
    out = mbox_safe(text)
    assert out.startswith("From 0000") and ">From observation" in out and "\n+From here\n" in out


def test_only_the_stable_branch_of_mainline_counts_as_floating(tmp_path):
    from qlp import bump
    assert bump.floating("branch:linux-7.3.y", None)
    assert not bump.floating("branch:linux-7.3.y", "https://github.com/radxa/kernel.git")
    assert not bump.floating("branch:linux-7.0.11", None) and not bump.floating("tag:v7.3.1", None)
    (tmp_path / "Makefile").write_text("# SPDX\nVERSION = 7\nPATCHLEVEL = 3\nSUBLEVEL = 9\nEXTRAVERSION =\n")
    assert bump.version_of(tmp_path) == "v7.3.9"


def test_status_lists_the_picks_past_the_run_limit():
    from qlp.status import render

    res = {"family": "f", "target": "edge", "repo": "https://github.com/radxa/kernel.git", "candidates": [
        {"sha": "aa1b89e1c3b7" + "0" * 28, "status": "pending", "subject": "media: qcom: iris: venc: add the HEVC tier control",
         "reason": "over the 40 patch limit for one run"},
        {"sha": "b" * 40, "status": "pending", "subject": "s", "reason": "waiting for the AI assessment"}]}
    text = render(res, None, None, [])
    assert "1 picked, past the patch limit of one run" in text and "radxa/kernel/commit/aa1b89e1c3b7" in text
    assert "1 commit waits for the AI" in text


def test_board_dt_follows_a_dtb_built_from_a_base_and_overlays(tmp_path):
    from qlp.track import dtb_sources

    d = tmp_path / "arch/arm64/boot/dts/qcom"
    d.mkdir(parents=True)
    (d / "Makefile").write_text("dtb-y += board-base.dtb\nboard-dtbs := board-base.dtb board-extra.dtbo\n")
    (d / "board-base.dts").write_text('#include "soc.dtsi"\n')
    (d / "board-extra.dtso").write_text("/dts-v1/;\n")
    assert dtb_sources(tmp_path, "qcom/board.dtb") == [d / "board-base.dts", d / "board-extra.dtso"]
    assert dtb_sources(tmp_path, "qcom/board-base.dtb") == [d / "board-base.dts"]


def test_the_bump_plan_is_reused_while_its_inputs_stay_the_same(tmp_path, monkeypatch):
    from qlp import bump, track

    calls = []

    def prepare(family, target, *a, **k):
        calls.append(family)
        return bump.BumpPlan(to="v9.9.9", base="tag:v9.9.8", manual=manual, tip="beef")

    manual = {}
    monkeypatch.setattr(track, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(track, "fetch_base", lambda src, ref: "abc")
    monkeypatch.setattr(bump, "prepare", prepare)
    monkeypatch.setattr(track, "_has", lambda sha: True)
    job = ("tag:v9.9.8", "tag:v9.9.9", "v9.9.9", "bump")
    assert track._bump_plan("qrb2210", "edge", job, {}, {}, set()).to == "v9.9.9"
    assert track._bump_plan("qrb2210", "edge", job, {}, {}, set()).to == "v9.9.9" and len(calls) == 1
    track._bump_plan("qrb2210", "edge", job, {}, {"0001-x.patch": {"text": "t"}}, set())
    assert len(calls) == 2  # the open pull request changed a patch
    manual["0002-y.patch"] = "conflicts in a.c, the AI budget ran out and the next run tries again"
    job2 = ("tag:v9.9.8", "tag:v9.9.10", "v9.9.10", "bump")
    track._bump_plan("qrb2210", "edge", job2, {}, {}, set())
    track._bump_plan("qrb2210", "edge", job2, {}, {}, set())
    assert len(calls) == 4  # a plan that waited for the budget is asked again
    manual.clear()
    plan = {"commits": {"0003-z.patch": "dead"}, "tip": "dead"}
    monkeypatch.setattr(bump, "prepare", lambda *a, **k: (calls.append(1), bump.BumpPlan(to="v9.9.11", base="b", **plan))[1])
    monkeypatch.setattr(track, "_has", lambda sha: False)
    job3 = ("tag:v9.9.8", "tag:v9.9.11", "v9.9.11", "bump")
    track._bump_plan("qrb2210", "edge", job3, {}, {}, set())
    track._bump_plan("qrb2210", "edge", job3, {}, {}, set())
    assert len(calls) == 6  # the commits the review needs are gone, the plan is made again


def test_every_conflict_kind_needs_a_call_and_reads_as_words():
    from qlp.model import CONFLICTS, Status
    from qlp.status import render

    res = {"family": "f", "target": "edge", "candidates": [
        {"sha": f"{i}" * 40, "status": str(s), "subject": f"s{i}", "reason": "r"} for i, s in enumerate(sorted(CONFLICTS))]}
    text = render(res, None, None, [])
    assert f"{len(CONFLICTS)} items need your call" in text and "build failed" in text and "build_failed" not in text
    assert "`decisions/f/edge.yaml`" in text
    assert json.dumps({"s": Status.WAITS}) == '{"s": "waits"}' and Status.WAITS == "waits"


def test_qlp_pr_refuses_a_result_of_another_schema(tmp_path, monkeypatch):
    from qlp import pr, status

    seen = []
    monkeypatch.setattr(status, "update", lambda res, log_url, prs: seen.append(res))
    path = tmp_path / "track.json"
    path.write_text(json.dumps({"schema": 1, "family": "f", "target": "edge", "candidates": []}))
    assert pr.open_or_update(str(path), None, "url") == []
    assert seen and "schema 1" in seen[0]["crashed"]


def test_the_bump_review_shows_what_the_release_changed_around_our_patch(tmp_path, monkeypatch):
    import subprocess

    from qlp import track
    from qlp.ai.config import AIConfig

    work = tmp_path / "work" / "bump-f-edge"
    work.mkdir(parents=True)
    run = lambda *a: subprocess.run(["git", *a], cwd=work, check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
    run("init", "-q")
    run("config", "user.email", "t@t")
    run("config", "user.name", "t")
    src = work / "apr.c"
    src.write_text("int add(void)\n{\n\treturn 0;\n}\n\nint other(void)\n{\n\treturn 1;\n}\n")
    run("add", ".")
    run("commit", "-qm", "base")
    old = run("rev-parse", "HEAD")
    src.write_text(src.read_text().replace("\treturn 0;", "\tput_device(dev);\n\treturn 0;"))
    run("commit", "-qam", "release")
    new = run("rev-parse", "HEAD")
    src.write_text(src.read_text().replace("\treturn 1;", "\treturn 2;"))
    run("commit", "-qam", "soc: qcom: apr: our fix")
    ours = run("rev-parse", "HEAD")
    seen = {}

    def fake_review(applied, work_, family, base, prof, built, cfg, state, extra=None, **kw):
        seen.update(applied=applied, extra=extra, base=base)
        return {applied[0][0].sha: {"verdict": "concern", "notes": ["check the put_device"], "test": "t", "sha": ours}}, ""

    monkeypatch.setattr(track, "worktree", lambda name, sha: work)
    monkeypatch.setattr(track, "review", fake_review)
    res = track.TrackResult("f", "edge", "s", "r", "b", "t", "tag:v1")
    res.bump = {"to": "v2", "base": "tag:v1", "refresh": {}, "commits": {"0046-x.patch": ours}, "span": [old, new], "tip": ours,
                "resolved": {"0046-x.patch": {"how": "by hand"}}}
    r = track.Run("f", "edge", {}, {}, {}, {}, False, 40, False)
    r.res, r.cfg, r.prof = res, AIConfig(), "p"
    track._review_bump(r)
    c, sha = seen["applied"][0]
    assert sha == ours == c.sha and c.patch_file == "0046-x.patch" and c.subject == "soc: qcom: apr: our fix" and "rebased (by hand) onto v2" in c.reason
    assert "+\tput_device(dev);" in seen["extra"][ours] and "from v1 to v2" in seen["extra"][ours]
    assert seen["base"] == "v2"
    assert res.bump["review"] == {"0046-x.patch": {"verdict": "concern", "notes": ["check the put_device"], "test": "t"}}
    seen.clear()
    res.bump = {**res.bump, "resolved": {}, "refresh": {"0046-x.patch": "t"}, "span": [new, new], "review": {}}
    track._review_bump(r)
    assert not seen and res.bump["review"] == {}  # a refresh the release did not cause is not reviewed
