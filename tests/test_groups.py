import subprocess as sp
from types import SimpleNamespace

from qlp import groups


def _c(sha, subject, author="Radxa", paths=(), **kw):
    base = {"follows": "", "overlay": "", "fixes": "", "upstream_file": "", "ai": {}, "reason": "", "review": {}}
    return SimpleNamespace(sha=sha, subject=subject, author=author, paths=list(paths), **{**base, **kw})


def test_series_id_drops_the_patch_number():
    assert groups.series_id("x\nLink: https://lore.kernel.org/r/20251201-dp-hpd-v3-2-abcdef123456@oss.qualcomm.com\n") == \
        "20251201-dp-hpd-v3"
    assert groups.series_id("Link: https://patch.msgid.link/20251201101010.1234-3-me@host.org") == "20251201101010.1234"
    assert groups.series_id("no link") == ""


def test_plan_groups_by_series_date_fix_and_sync(monkeypatch):
    info = {"1": (1000, "Link: https://lore.kernel.org/r/2025-dp-v2-1-aa@x"), "2": (5000, "Link: https://lore.kernel.org/r/2025-dp-v2-2-bb@x"),
            "3": (2000, ""), "4": (2060, ""), "8": (9000, "")}
    monkeypatch.setattr(groups, "_info", lambda work, sha: info.get(sha, (0, "")))
    picks = [_c("1", "drm/msm/dp: a"), _c("3", "PCI: dwc: x", author="A"), _c("4", "PCI: qcom: y", author="B"),
             _c("2", "drm/msm/dp: b"), _c("5", "iris: fix", fixes="0050-iris.patch"),
             _c("6", "overlay", overlay="families/f/x.dtso", follows="radxa:x.dtso:abc"),
             _c("7", "media: foo", ai={"depends_on": ["5555555"]}), _c("8", "clk: qcom: z")]
    picks[4].sha = "5555555" + "0" * 33
    plan = groups.plan(picks, None)
    assert [g.shas for g in plan] == [["1", "2"], ["3", "4"], [picks[4].sha, "7"], ["6"], ["8"]]
    assert plan[3].id == "sync-files" and plan[0].id.startswith("series-drm-msm-dp-a-")
    assert plan[1].id.startswith("series-pci-dwc-x-") and plan[1].id == groups.plan(picks, None)[1].id


def _git(cwd, *a):
    return sp.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_a_group_that_needs_another_one_is_merged(tmp_path):
    w = tmp_path
    _git(w, "init", "-q", "-b", "main")
    (w / "a.c").write_text("one\n")
    (w / "b.c").write_text("x\n")
    _git(w, "add", "."), _git(w, "commit", "-qm", "base")
    series = _git(w, "rev-parse", "HEAD")
    (w / "a.c").write_text("one\ntwo\n")
    _git(w, "commit", "-qam", "A1")
    a1 = _git(w, "rev-parse", "HEAD")
    (w / "b.c").write_text("y\n")
    _git(w, "commit", "-qam", "B")
    b = _git(w, "rev-parse", "HEAD")
    (w / "a.c").write_text("one\ntwo\nthree\n")
    _git(w, "commit", "-qam", "C needs A1")
    c = _git(w, "rev-parse", "HEAD")
    plan = [groups.Group("ga", "k1", ["A1"], paths=["a.c"]), groups.Group("gb", "k2", ["B"], paths=["b.c"]),
            groups.Group("gc", "k3", ["C"], paths=["a.c"])]
    ident = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    out, alone = groups.standalone(plan, {"A1": a1, "B": b, "C": c}, w, series, ident)
    assert [(g.id, g.shas) for g in out] == [("ga", ["A1", "C"]), ("gb", ["B"])]
    assert set(alone) == {"A1", "B", "C"}


def test_defconfig_commits_become_kernel_config_options():
    from qlp import kconfig

    diff = "+CONFIG_VIDEO_QCOM_CAMSS_OPE=m\n+CONFIG_SENSORS_EMC2305=m\n-CONFIG_OLD=y\n+# CONFIG_FOO is not set\n"
    assert kconfig.only_defconfig(["arch/arm64/configs/defconfig"]) and not kconfig.only_defconfig(["arch/arm64/configs/defconfig", "a.c"])
    want = kconfig.wanted(diff)
    assert want == {"VIDEO_QCOM_CAMSS_OPE": "m", "SENSORS_EMC2305": "m"}
    assert kconfig.missing(want, {"CONFIG_VIDEO_QCOM_CAMSS_OPE": "y"}) == {"SENSORS_EMC2305": "m"}
    text = "CONFIG_A=y\n# CONFIG_SENSORS_EMC2305 is not set\n"
    assert kconfig.edit(text, {"SENSORS_EMC2305": "m", "B": "y"}) == "CONFIG_A=y\nCONFIG_SENSORS_EMC2305=m\nCONFIG_B=y\n"
    c = _c("9", "arm64: defconfig: x", config_file="families/f/targets/edge/kernel.config")
    assert groups.special(c) == "config" and groups.group_id("config", c) == "kernel-config"


def test_fallback_title_of_a_single_patch_is_its_subject():
    from qlp import describe

    g = groups.Group("x", "run:1:", ["1"])
    msg = ("clk: qcom: clk-rcg2: fix mnd\n\nThe M/N computation overflowed a u16 and\nleft pre_div at 0.\n\n"
           "Second paragraph.\n\nSigned-off-by: A <a@b>\n")
    describe.fallback(g, [_c("1", "clk: qcom: clk-rcg2: fix mnd", reason="notes; terse", kconfig={})], {"1": msg})
    assert g.title == "clk: qcom: clk-rcg2: fix mnd"
    assert g.text == "The M/N computation overflowed a u16 and left pre_div at 0. Second paragraph."
    lst = "s\n\nFix three bugs in the MND math:\n\n1) n_max is a u16\n   and overflows.\n\n2) pre_div is 0.\n"
    assert describe.paragraph(lst) == "Fix three bugs in the MND math."
    log = "s\n\nRequests race. Two threads, 20000 runs:\n\n  MISMATCH=17030\n\nA mismatch is a stale frame.\n"
    assert describe.paragraph(log) == "Requests race. A mismatch is a stale frame."
    assert describe.paragraph("subject\n\nSigned-off-by: A <a@b>\n(cherry picked from commit abc)\n") == ""
    g2 = groups.Group("y", "run:2:", ["1", "2"])
    describe.fallback(g2, [_c("1", "media: iris: a", kconfig={}), _c("2", "media: iris: b", kconfig={})])
    assert g2.title == "media: iris: 2 patches from one series"


def test_fallback_title_of_config_and_mixed_groups():
    from qlp import describe

    g = groups.Group("kernel-config", "config", ["1"])
    describe.fallback(g, [_c("1", "arm64: defconfig: enable x", kconfig={"SENSORS_EMC2305": "m"})])
    assert g.title == "kernel.config: enable CONFIG_SENSORS_EMC2305"
    g2 = groups.Group("y", "run:2:", ["1", "2"])
    describe.fallback(g2, [_c("1", "rpmb: core: guard", kconfig={}), _c("2", "scsi: ufs: rpmb: decouple", kconfig={})])
    assert g2.title == "rpmb: core: guard and 1 more"
