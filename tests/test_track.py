"""Tracker helpers, no network."""

import pytest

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


def test_folded_subjects_are_read_whole(tmp_path, monkeypatch):
    from qlp import track

    arch = tmp_path / "families" / "f" / "targets" / "edge" / "archive"
    arch.mkdir(parents=True)
    (arch / "0001-x.patch").write_text("From 0000 Mon Sep 17 00:00:00 2001\nSubject: [PATCH] drm/msm/dp: a long subject\n that goes on\n\n"
                                      "---\ndiff --git a/x b/x\n")
    monkeypatch.setattr(track, "target_dir", lambda f, t: arch.parent)
    keys = track.our_series("f", "edge")
    assert "drm/msm/dp: a long subject that goes on" in keys["subjects"]


def test_first_free_number_stays_in_the_source_range(tmp_path):
    from qlp.track import _first_free

    for n in (5, 120, 304):
        (tmp_path / f"{n:04d}-x.patch").write_text("x")
    assert _first_free(tmp_path, 100, 299, set()) == 121
    assert _first_free(tmp_path, 100, 299, {121}) == 122
    assert _first_free(tmp_path, 300, 304, set()) is None


def test_message_lines_starting_with_from_are_escaped():
    from qlp.track import mbox_safe

    text = ("From 0000000000000000000000000000000000000000 Mon Sep 17 00:00:00 2001\nSubject: [PATCH] x\n\n"
            "From observation, the block\nkeeps state.\n---\n a.c | 1 +\n\ndiff --git a/a.c b/a.c\n+From here\n")
    out = mbox_safe(text)
    assert out.startswith("From 0000") and ">From observation" in out and "\n+From here\n" in out


def test_board_dt_follows_a_dtb_built_from_a_base_and_overlays(tmp_path):
    from qlp.track import dtb_sources

    d = tmp_path / "arch/arm64/boot/dts/qcom"
    d.mkdir(parents=True)
    (d / "Makefile").write_text("dtb-y += board-base.dtb\nboard-dtbs := board-base.dtb board-extra.dtbo\n")
    (d / "board-base.dts").write_text('#include "soc.dtsi"\n')
    (d / "board-extra.dtso").write_text("/dts-v1/;\n")
    assert dtb_sources(tmp_path, "qcom/board.dtb") == [d / "board-base.dts", d / "board-extra.dtso"]
    assert dtb_sources(tmp_path, "qcom/board-base.dtb") == [d / "board-base.dts"]


def test_an_overlay_of_our_board_counts_as_our_device_tree(tmp_path):
    from qlp.evidence import collect

    dts = "arch/arm64/boot/dts/qcom/qcs6490-radxa-dragon-q6a.dts"
    ev = collect(["arch/arm64/boot/dts/qcom/Makefile", "arch/arm64/boot/dts/qcom/qcs6490-radxa-dragon-q6a-kvm.dtso"],
                 "", tmp_path, {}, {dts}, set(), str)
    assert ev.verdict()[0] == "assess"
    assert ev.board_dt == ["arch/arm64/boot/dts/qcom/qcs6490-radxa-dragon-q6a-kvm.dtso"]
    other = collect(["arch/arm64/boot/dts/qcom/qcs6490-radxa-dragon-q6b.dts"], "", tmp_path, {}, {dts}, set(), str)
    assert other.verdict()[0] == "skip"


def test_ls_remote_is_asked_again_after_a_timeout(monkeypatch):
    import subprocess
    from types import SimpleNamespace

    from qlp import gitops

    calls = []

    def fake(argv, **kw):
        calls.append(argv)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        return SimpleNamespace(returncode=0, stdout="abc\trefs/heads/main\n", stderr="")
    monkeypatch.setattr(gitops.subprocess, "run", fake)
    monkeypatch.setattr(gitops.time, "sleep", lambda s: None)
    assert gitops.ls_remote("--heads", "u") == "abc\trefs/heads/main\n" and len(calls) == 2
    calls.clear()
    monkeypatch.setattr(gitops.subprocess, "run", lambda argv, **kw: SimpleNamespace(returncode=128, stdout="", stderr="fatal: x"))
    with pytest.raises(RuntimeError, match="fatal: x, 3 tries"):
        gitops.ls_remote("--heads", "u")


def test_copy_comparison_skips_a_file_we_do_not_carry_yet(tmp_path, monkeypatch):
    from qlp import compare, track
    from qlp.ai.config import AIConfig
    from qlp.track import Candidate, TrackResult

    (tmp_path / "0067-ours.patch").write_text("From 0 Mon Sep 17 00:00:00 2001\n")
    res = TrackResult("sm8750", "edge", "rocknix", "r", "b", "t", "v")
    for name in ("0067-ours.patch", "0068-new.patch"):
        res.candidates.append(Candidate(sha="a" * 40, subject=name, author="a", paths=[], status="maybe", url="u",
                                        upstream_file=name))
    asked, warns = [], []
    monkeypatch.setenv("QLP_AI_API_KEY", "k")
    monkeypatch.setattr(track.log, "warn", lambda msg, **k: warns.append(msg))
    monkeypatch.setattr(compare, "explain", lambda n, name, *a: asked.append(name) or {"verdict": "keep-ours"})
    monkeypatch.setattr(track.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": ""})())
    track.explain_differences(res, AIConfig(model="m"), {}, tmp_path, "s", tmp_path, "sm8750", "edge",
                              {"KERNELPATCHDIR": "archive/sm8750-7.3"}, "")
    assert asked == ["0067-ours.patch"] and not warns
