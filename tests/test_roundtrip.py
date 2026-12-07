"""Import and export must be lossless. These run on a scratch copy imported at the pinned armbian/build
commit, so they test the mechanism and not whether the repo is in sync (qlp check reports that)."""

import io
import shutil
import subprocess
import tarfile

import pytest
import yaml

from qlp import importer, layout
from qlp.armbian import ArmbianRepo


def _extract(repo, paths, dest):
    data = subprocess.run(["git", "-C", str(repo.path), "archive", repo.sha, "--", *paths],
                          check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        t.extractall(dest, filter="data")


@pytest.fixture
def sandbox(armbian_repo, tmp_path, monkeypatch):
    """Families dir with only family.yaml files, imported from the pinned armbian/build commit."""
    fams = tmp_path / "families"
    repos = {}
    for fam in layout.all_families():
        (fams / fam).mkdir(parents=True)
        shutil.copy(layout.FAMILIES_DIR / fam / "family.yaml", fams / fam / "family.yaml")
        sha = yaml.safe_load((layout.FAMILIES_DIR / fam / importer.LOCK_NAME).read_text())["armbian_sha"]
        repos[fam] = ArmbianRepo(str(armbian_repo.path), sha)
    monkeypatch.setattr(layout, "FAMILIES_DIR", fams)
    monkeypatch.setattr(importer, "FAMILIES_DIR", fams)
    for fam, repo in repos.items():
        importer.import_family(repo, fam)
    return repos


def test_import_then_compare_is_clean(sandbox):
    for fam, repo in sandbox.items():
        assert importer.roundtrip_diff(repo, fam) == [], fam


def test_export_into_armbian_tree_is_noop(sandbox, tmp_path):
    for fam, repo in sandbox.items():
        dest = tmp_path / f"armbian-{fam}"
        paths = [m.armbian for m in layout.mirrors_for(fam, importer.load_lock(fam))]
        _extract(repo, paths, dest)
        assert importer.export_family(fam, dest) == [], fam


def test_export_removes_stray_files(sandbox, tmp_path):
    fam, repo = next(iter(sandbox.items()))
    m = next(m for m in layout.mirrors_for(fam, importer.load_lock(fam)) if m.is_dir)
    dest = tmp_path / "armbian"
    _extract(repo, [m.armbian], dest)
    stray = dest / m.armbian / "9999-stray.patch"
    stray.write_text("x")
    changed = [c for c in importer.export_family(fam, dest) if c.startswith(m.armbian + "/")]
    assert changed == [f"{m.armbian}/9999-stray.patch"]
    assert not stray.exists()
