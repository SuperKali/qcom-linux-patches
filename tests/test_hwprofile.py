from qlp import hwprofile, layout


def test_summarize_dt_splits_external_chips_and_soc_blocks():
    nodes = [("/", ["radxa,dragon-q6a", "qcom,qcs6490"]),
             ("soc@0/i2c@984000/rtc@68", ["st,m41t11"]),
             ("soc@0/display-subsystem@ae00000", ["qcom,sc7280-mdss"]),
             ("regulator-vcc", ["regulator-fixed"])]
    lines = hwprofile.summarize_dt(nodes)
    assert lines[0] == "external chips enabled in our device tree: st,m41t11 on i2c"
    assert lines[1] == "SoC blocks enabled: sc7280-mdss"


def test_curated_profile_lines(tmp_path, monkeypatch):
    (tmp_path / "fam" / "boards").mkdir(parents=True)
    (tmp_path / "fam" / "boards" / "b.yaml").write_text(
        "components:\n  - role: Wi-Fi\n    part: AIC8800\n    bus: SDIO\n    linux: aic8800 (out of tree)\n")
    monkeypatch.setattr(hwprofile, "FAMILIES_DIR", tmp_path)
    assert hwprofile.curated("fam", "b") == ["Wi-Fi: AIC8800 on SDIO [aic8800 (out of tree)]"]
    assert hwprofile.curated("fam", "missing") == []
