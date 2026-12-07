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
