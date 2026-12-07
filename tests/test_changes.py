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
    assert len(plan(["tools/qlp/apply.py"])["apply"]) == 6
    assert len(plan(None)["apply"]) == 6 and plan(None)["tests"]


def test_workflow_or_image_change_runs_nothing():
    p = plan([".github/workflows/track.yml", "docs/images/pipeline.png"])
    assert p["apply"] == [] and not p["tests"] and not p["lint"]
