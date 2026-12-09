"""Patch directories: change ids and the ROCKNIX release."""


def test_change_id_ignores_context_signature_and_blank_lines():
    from qlp.patchdir import change_id

    a = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,3 +1,3 @@\n ctx\n-old\n+new\n"
    b = "Subject: x\n\n---\ndiff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -10,3 +10,3 @@\n other\n-old\n+new\n\n-- \nArmbian\n"
    assert change_id(a) == change_id(b) != change_id(a.replace("+new", "+newer"))


def test_change_id_ignores_bullets_in_the_commit_message():
    from qlp.patchdir import change_id

    diff = "diff --git a/x b/x\nindex 1..2 100644\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new\n"
    ours = "From 0000 Mon Sep 17\nSubject: x\n\n- fixed this\n- and that\n---\n x | 2 +-\n\n" + diff.replace("1..2", "111111111111..222222222222") + "-- \nArmbian\n"
    assert change_id(ours) == change_id(diff)


def test_rocknix_release_is_read_from_the_device_case():
    from qlp.patchdir import _tag, rocknix_release

    mk = 'case ${DEVICE} in\n  S922X)\n    PKG_VERSION="7.3.7"\n    ;;\n  AMD64|SM8650|SM8750)\n    PKG_VERSION="7.2"\n    ;;\nesac\n'
    assert rocknix_release(mk, "SM8750") == "7.2" and rocknix_release(mk, "S922X") == "7.3.7" and rocknix_release(mk, "RK3588") is None
    assert _tag("7.2") == "v7.2" and _tag("7.3.7") == "v7.3.7"
