import subprocess as sp

from qlp.track import in_base


def _git(cwd, *a):
    return sp.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp_path, text):
    _git(tmp_path, "init", "-q", "-b", "base")
    (tmp_path / "f.c").write_text(text)
    _git(tmp_path, "add", "."), _git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def _vendor_commit(w, before, after):
    """A commit on another branch that changes f.c from before to after, returned with HEAD back on base."""
    _git(w, "switch", "-q", "-c", f"v{abs(hash(after)) % 10**6}")
    (w / "f.c").write_text(before)
    _git(w, "commit", "-q", "--allow-empty", "-am", "vendor context")
    (w / "f.c").write_text(after)
    _git(w, "commit", "-qam", "vendor fix")
    sha = _git(w, "rev-parse", "HEAD")
    _git(w, "switch", "-q", "base")
    return sha


LINES = "".join(f"\tint value_{i} = compute_something({i});\n" for i in range(6))
FIX = "\tidr_remove(&apr->svcs_idr, svc->id);\n"


def test_a_fix_the_base_has_in_another_form_counts_as_carried(tmp_path):
    w = _repo(tmp_path, "static int f(void)\n{\n" + FIX + LINES + "}\n")  # stable put the line elsewhere
    sha = _vendor_commit(w, "static int f(void)\n{\n\tvendor_only_call(1, 2, 3);\n" + LINES + "}\n",
                         "static int f(void)\n{\n\tvendor_only_call(1, 2, 3);\n" + LINES + FIX + "}\n")
    assert in_base(w, sha)


def test_a_missing_fix_is_not_carried(tmp_path):
    w = _repo(tmp_path, "static int f(void)\n{\n" + LINES + "}\n")
    sha = _vendor_commit(w, "static int f(void)\n{\n\tvendor_only_call(1, 2, 3);\n" + LINES + "}\n",
                         "static int f(void)\n{\n\tvendor_only_call(1, 2, 3);\n" + LINES + FIX + "}\n")
    assert not in_base(w, sha)


def test_a_line_the_file_already_had_once_does_not_hide_a_second_copy(tmp_path):
    w = _repo(tmp_path, "static int f(void)\n{\n" + FIX + LINES + "}\n")
    sha = _vendor_commit(w, "static int f(void)\n{\n" + FIX + LINES + "}\n",
                         "static int f(void)\n{\n" + FIX + LINES + FIX + "}\n")
    assert not in_base(w, sha)


def test_a_removal_counts_as_carried_once_the_line_is_gone(tmp_path):
    w = _repo(tmp_path, "static int f(void)\n{\n" + LINES + "}\n")
    sha = _vendor_commit(w, "static int f(void)\n{\n" + FIX + LINES + "}\n", "static int f(void)\n{\n" + LINES + "}\n")
    assert in_base(w, sha)
    (w / "f.c").write_text("static int f(void)\n{\n" + FIX + LINES + "}\n")
    _git(w, "commit", "-qam", "base still has it")
    assert not in_base(w, sha)
