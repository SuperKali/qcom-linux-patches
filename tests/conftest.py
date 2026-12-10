import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))


@pytest.fixture
def armbian_repo():
    path = os.environ.get("QLP_ARMBIAN")
    if not path:
        pytest.skip("set QLP_ARMBIAN to an armbian/build clone")
    from qlp.armbian import ArmbianRepo
    return ArmbianRepo(path, os.environ.get("QLP_ARMBIAN_REF", "upstream/main"))


@pytest.fixture(autouse=True)
def fresh_ai_counters():
    """The run budget and the log totals are per process, tests must not share them."""
    from qlp import ailog, compare
    from qlp.ai import harness

    harness._RUN_CALLS = 0
    harness.DEFERRED.clear()
    ailog.STATS.clear()
    compare.reset()
    yield
    harness.DEFERRED.clear()


@pytest.fixture(autouse=True)
def no_retry_waits(monkeypatch):
    """Provider retries wait minutes in production, not in tests."""
    from qlp.ai import providers

    monkeypatch.setattr(providers, "RETRY_WAITS", (0, 0, 0, 0, 0))


@pytest.fixture(autouse=True)
def no_git_on_this_checkout(tmp_path, monkeypatch):
    """Branch code resets and switches the checkout it runs in. Tests point it at a temporary repo of their own."""
    from qlp.publish import branches

    monkeypatch.setattr(branches, "REPO_ROOT", tmp_path / "not-a-repo")


@pytest.fixture(autouse=True)
def local_shell(monkeypatch):
    """The AI shell runs as the caller in tests, also on CI, and the provider quota is never fetched."""
    from qlp.ai import quota

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("QLP_AI_USER", raising=False)
    monkeypatch.setenv("QLP_AI_UNSAFE_SHELL", "1")
    monkeypatch.setitem(quota._CACHE, "at", 0.0)
    monkeypatch.setitem(quota._CACHE, "value", None)
    monkeypatch.setattr(quota, "url", lambda cfg: "")
