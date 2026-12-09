from qlp.changes import plan


def names(p):
    return {f"{t['family']}/{t['target']}" for t in p["apply"]}


def test_readme_only_runs_lint():
    p = plan(["README.md"])
    assert p["apply"] == [] and not p["tests"] and p["lint"]


def test_patch_change_applies_only_its_target():
    p = plan(["families/qcs6490/targets/edge/archive/0119-x.patch"])
    assert names(p) == {"qcs6490/edge"} and p["tests"] and not p["lint"]


def test_family_yaml_applies_all_targets_of_that_family():
    assert names(plan(["families/sc8280xp/family.yaml"])) == {"sc8280xp/edge", "sc8280xp/vendor"}


def test_apply_code_or_unknown_base_checks_everything():
    assert len(plan(["tools/qlp/apply.py"])["apply"]) == 7
    assert len(plan(None)["apply"]) == 7 and plan(None)["tests"]


def test_a_workflow_change_runs_the_checks_but_no_patches():
    p = plan([".github/workflows/track.yml"])
    assert p["apply"] == [] and p["tests"] and not p["lint"]
    p = plan(["docs/images/pipeline.png"])
    assert p["apply"] == [] and not p["tests"] and not p["lint"]


def test_a_u_boot_patch_checks_only_u_boot():
    assert plan(["families/qrb2210/u-boot/archive/0001-qcom-add-extlinux.patch"])["apply"] == [{"family": "qrb2210", "target": "u-boot"}]


def test_kernel_builds_run_only_for_targets_whose_own_files_changed():
    assert plan(["tools/qlp/apply.py"])["build"] == []
    assert plan(["families/qcs6490/targets/edge/kernel.config"])["build"] == [{"family": "qcs6490", "target": "edge"}]
    assert plan(["families/qrb2210/u-boot/archive/0001-x.patch"])["build"] == []
    assert len(plan(None)["build"]) == 6


def test_docs_pages_are_linted_but_images_are_not():
    assert plan(["docs/ai.md"])["lint"] and not plan(["docs/images/pipeline.png"])["lint"]
