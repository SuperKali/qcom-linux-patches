import io
import subprocess
import tarfile

from qlp.importer import export_family, load_lock, roundtrip_diff
from qlp.layout import all_families, mirrors_for


def _extract(repo, paths, dest):
    data = subprocess.run(["git", "-C", str(repo.path), "archive", repo.sha, "--", *paths],
                          check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        t.extractall(dest, filter="data")


def test_repo_matches_armbian(armbian_repo):
    for fam in all_families():
        assert roundtrip_diff(armbian_repo, fam) == [], fam


def test_export_into_armbian_tree_is_noop(armbian_repo, tmp_path):
    for fam in all_families():
        paths = [m.armbian for m in mirrors_for(fam, load_lock(fam))]
        _extract(armbian_repo, paths, tmp_path)
        assert export_family(fam, tmp_path) == [], fam


def test_export_removes_stray_files(armbian_repo, tmp_path):
    fam = all_families()[0]
    m = next(m for m in mirrors_for(fam, load_lock(fam)) if m.is_dir)
    _extract(armbian_repo, [m.armbian], tmp_path)
    stray = tmp_path / m.armbian / "9999-stray.patch"
    stray.write_text("x")
    changed = [c for c in export_family(fam, tmp_path) if c.startswith(m.armbian + "/")]
    assert changed == [f"{m.armbian}/9999-stray.patch"]
    assert not stray.exists()
