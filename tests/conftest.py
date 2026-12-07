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
