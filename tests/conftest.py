import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@pytest.fixture
def cv2():
    return pytest.importorskip("cv2")


@pytest.fixture
def np():
    return pytest.importorskip("numpy")


@pytest.fixture
def project_root() -> Path:
    return ROOT
