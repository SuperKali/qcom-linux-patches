"""Bumps: floating bases, plan reuse and the AI review of our patches."""


def test_only_the_stable_branch_of_mainline_counts_as_floating(tmp_path):
    from qlp import bump
    assert bump.floating("branch:linux-7.3.y", None)
    assert not bump.floating("branch:linux-7.3.y", "https://github.com/radxa/kernel.git")
    assert not bump.floating("branch:linux-7.0.11", None) and not bump.floating("tag:v7.3.1", None)
    (tmp_path / "Makefile").write_text("# SPDX\nVERSION = 7\nPATCHLEVEL = 3\nSUBLEVEL = 9\nEXTRAVERSION =\n")
    assert bump.version_of(tmp_path) == "v7.3.9"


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


def test_the_bump_flags_what_the_release_removed_that_our_patch_still_uses(tmp_path):
    import subprocess

    from qlp.release import removed_uses

    run = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=tmp_path, check=True,  # noqa: E731
                                    capture_output=True, text=True).stdout.strip()
    run("init", "-q")
    drv, dts = tmp_path / "vpu.c", tmp_path / "board.dts"
    drv.write_text('static const char *fw[] = {\n\t"qcom/vpu/vpu20_p1.mbn",\n\t"qcom/vpu/vpu20_p1_gen2_s6.mbn",\n};\n'
                   "int iris_detect_gen2(void);\n")
    dts.write_text("/ {\n};\n")
    run("add", "."), run("commit", "-qm", "base")
    old = run("rev-parse", "HEAD")
    drv.write_text('static const char *fw[] = {\n\t"qcom/vpu/vpu20_p1.mbn",\n};\n')
    run("commit", "-qam", "Revert gen2")
    new = run("rev-parse", "HEAD")
    dts.write_text('/ {\n\tfirmware-name = "qcom/vpu/vpu20_p1_gen2_s6.mbn";\n\tfirmware-name = "qcom/vpu/vpu20_p1.mbn";\n};\n')
    run("commit", "-qam", "dts: use gen2")
    ours = run("rev-parse", "HEAD")
    assert removed_uses(tmp_path, [old, new], {"0015-dts.patch": ours}, ours) == [
        {"patch": "0015-dts.patch", "token": "qcom/vpu/vpu20_p1_gen2_s6.mbn", "was": "vpu.c"}]
    drv.write_text(drv.read_text() + 'const char *back = "qcom/vpu/vpu20_p1_gen2_s6.mbn";\n')
    run("commit", "-qam", "backport gen2 again")
    tip = run("rev-parse", "HEAD")
    assert removed_uses(tmp_path, [old, new], {"0015-dts.patch": ours}, tip) == []  # another patch brings it back
    run("reset", "-q", "--hard", ours)
    (tmp_path / "other.c").write_text("int unrelated;\n")
    run("add", "."), run("commit", "-qm", "second patch of the same file")
    second = run("rev-parse", "HEAD")
    assert removed_uses(tmp_path, [old, new], {"0015-dts.patch:1": ours, "0015-dts.patch:2": second}, second) == [
        {"patch": "0015-dts.patch", "token": "qcom/vpu/vpu20_p1_gen2_s6.mbn", "was": "vpu.c"}]  # only the first one adds it
    run("reset", "-q", "--hard", ours)
    drv.write_text(drv.read_text().replace("};", '\t"qcom/vpu/vpu20_p1_gen2_s6.mbn",\n};'))
    run("commit", "-qam", "reapply gen2")
    back = run("rev-parse", "HEAD")
    assert removed_uses(tmp_path, [old, new], {"0015-dts.patch": ours, "0700-reapply.patch": back}, back) == []  # we put it back
    run("reset", "-q", "--hard", ours)
    dts.write_text('/ {\n\tfirmware-name = "qcom/vpu/vpu20_p1.mbn";\n};\n')
    run("commit", "-qam", "dts: back to gen1")
    later = run("rev-parse", "HEAD")
    assert removed_uses(tmp_path, [old, new], {"0015-dts.patch": ours, "0016-dts.patch": later}, later) == []  # no use left


def test_a_longer_name_does_not_hide_a_removed_one(tmp_path):
    import subprocess

    from qlp.release import removed_uses

    run = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=tmp_path, check=True,  # noqa: E731
                                    capture_output=True, text=True).stdout.strip()
    run("init", "-q")
    drv, use = tmp_path / "core.c", tmp_path / "use.c"
    drv.write_text("int iris_detect_gen2(void);\n")
    run("add", "."), run("commit", "-qm", "base")
    old = run("rev-parse", "HEAD")
    drv.write_text("int iris_detect_gen2_v2(void);\n")
    run("commit", "-qam", "rename")
    new = run("rev-parse", "HEAD")
    use.write_text("int x(void) { return iris_detect_gen2(); }\n")
    run("add", "."), run("commit", "-qm", "use it")
    ours = run("rev-parse", "HEAD")
    assert removed_uses(tmp_path, [old, new], {"0001-use.patch": ours}, ours) == [
        {"patch": "0001-use.patch", "token": "iris_detect_gen2", "was": "core.c"}]


def test_a_longer_quoted_name_does_not_hide_a_removed_one(tmp_path):
    import subprocess

    from qlp.release import removed_uses

    run = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=tmp_path, check=True,  # noqa: E731
                                    capture_output=True, text=True).stdout.strip()
    run("init", "-q")
    drv, dts = tmp_path / "fw.c", tmp_path / "board.dts"
    drv.write_text('const char *fw = "firmware_gen2";\n')
    run("add", "."), run("commit", "-qm", "base")
    old = run("rev-parse", "HEAD")
    drv.write_text('const char *fw = "firmware_gen2-v2";\n')
    run("commit", "-qam", "rename")
    new = run("rev-parse", "HEAD")
    dts.write_text('firmware-name = "firmware_gen2";\n')
    run("add", "."), run("commit", "-qm", "dts")
    ours = run("rev-parse", "HEAD")
    assert removed_uses(tmp_path, [old, new], {"0001-dts.patch": ours}, ours) == [
        {"patch": "0001-dts.patch", "token": "firmware_gen2", "was": "fw.c"}]
