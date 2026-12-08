"""Tracker helpers and PR body, no network."""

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
    text = body(res, "https://paste.superkali.me/abc")
    assert "@dev" not in text and "1 commits we need did not apply cleanly" in text and "Full log: https://paste.superkali.me/abc" in text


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
