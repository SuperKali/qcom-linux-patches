"""Status issue rendering."""

import json


def test_status_fingerprint_ignores_counts_and_follows_items():
    from qlp.status import fingerprint, render

    a = {"family": "f", "target": "edge", "problems": ["the AI answered none of the 12 commits"], "candidates": []}
    b = {**a, "problems": ["the AI answered none of the 30 commits"]}
    assert fingerprint(a) == fingerprint(b)
    c = {**a, "candidates": [{"sha": "a" * 40, "status": "maybe", "subject": "s", "reason": "r"}]}
    assert fingerprint(a) != fingerprint(c)
    text = render(c, "https://log", None, [])
    assert "1 item needs your call" in text and "qlp-status" in text and "@" not in text.split("<!--")[0]


def test_status_lists_the_picks_past_the_run_limit():
    from qlp.status import render

    res = {"family": "f", "target": "edge", "repo": "https://github.com/radxa/kernel.git", "candidates": [
        {"sha": "aa1b89e1c3b7" + "0" * 28, "status": "pending", "subject": "media: qcom: iris: venc: add the HEVC tier control",
         "reason": "over the 40 patch limit for one run"},
        {"sha": "b" * 40, "status": "pending", "subject": "s", "reason": "waiting for the AI assessment"}]}
    text = render(res, None, None, [])
    assert "1 picked, past the patch limit of one run" in text and "radxa/kernel/commit/aa1b89e1c3b7" in text
    assert "1 commit waits for the AI" in text


def test_every_conflict_kind_needs_a_call_and_reads_as_words():
    from qlp.model import CONFLICTS, Status
    from qlp.status import render

    res = {"family": "f", "target": "edge", "candidates": [
        {"sha": f"{i}" * 40, "status": str(s), "subject": f"s{i}", "reason": "r"} for i, s in enumerate(sorted(CONFLICTS))]}
    text = render(res, None, None, [])
    assert f"{len(CONFLICTS)} items need your call" in text and "build failed" in text and "build_failed" not in text
    assert "`decisions/f/edge.yaml`" in text
    assert json.dumps({"s": Status.WAITS}) == '{"s": "waits"}' and Status.WAITS == "waits"


def test_a_copy_with_nothing_to_take_leaves_the_call_list():
    from qlp.status import fingerprint, render

    keep = {"items": [{"change": "offsets", "verdict": "keep-ours", "why": "7.3 context"}], "summary": "s"}
    take = {"items": [{"change": "crosstalk", "verdict": "take-theirs", "why": "fixed upstream"},
                      {"change": "offsets", "verdict": "keep-ours", "why": "7.3 context"}], "summary": "s"}
    base = {"family": "sm8750", "target": "edge", "candidates": []}
    calm = {"sha": "a" * 40, "status": "maybe", "subject": "leds", "reason": "r", "upstream_file": "0030.patch", "compare": keep}
    act = {"sha": "b" * 40, "status": "maybe", "subject": "wcd", "reason": "r", "upstream_file": "0073.patch", "compare": take}
    res = {**base, "candidates": [calm, act]}
    text = render(res, None, None, [])
    assert "1 item needs your call" in text and "| wcd |" in text and "| leds |" not in text.split("<details>")[0]
    assert "Nothing to take in 1 of our copies" in text and "`0030.patch`" in text
    assert fingerprint(res) == fingerprint({**base, "candidates": [act]})
    cut = {**calm, "compare": {**keep, "partial": True}}
    assert "2 items need your call" in render({**base, "candidates": [cut, act]}, None, None, [])


def test_a_long_diff_is_cut_for_the_model_but_keyed_whole(monkeypatch, tmp_path):
    from qlp import compare
    from qlp.ai import harness
    from qlp.ai.config import AIConfig

    seen = []

    class Res:
        status, calls, tool_log, errors = "ok", 1, [], []
        data = {"items": [{"change": "c", "verdict": "keep-ours", "why": "w"}], "summary": "s"}

    monkeypatch.setattr(harness, "run", lambda task, cfg, state, tools=None: seen.append(task) or Res())
    monkeypatch.setattr(compare, "ailog", type("L", (), {"call": staticmethod(lambda *a, **k: None)}))
    ctx = {"work": tmp_path, "vendor_range": "", "series": "s", "armbian_dir": "a"}
    head = "\n".join(f"-{i}" for i in range(compare.MAX_DIFF_LINES + 5))
    a = compare.explain("c1", "f", head + "\n+x", [], "u", "fam", ctx, AIConfig(model="m", api="openai"), tmp_path)
    compare.explain("c2", "f", head + "\n+y", [], "u", "fam", ctx, AIConfig(model="m", api="openai"), tmp_path)
    assert a["partial"] and "more lines" in seen[0].fields["FILE_JSON"]
    assert seen[0].meta["key_fields"]["diff"] != seen[1].meta["key_fields"]["diff"]
    short = compare.explain("c3", "f", "-a\n+b", [], "u", "fam", ctx, AIConfig(model="m", api="openai"), tmp_path)
    assert "partial" not in short
