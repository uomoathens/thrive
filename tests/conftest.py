from pathlib import Path

import os

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def root() -> Path:
    return ROOT


PRIVATE = Path(os.environ["THRIVE_PRIVATE_ROOT"]) if os.environ.get("THRIVE_PRIVATE_ROOT") else None


@pytest.fixture
def private_root() -> Path:
    if PRIVATE is None or not (PRIVATE / "results").exists():
        pytest.skip("the results are kept in the private store; set THRIVE_PRIVATE_ROOT to run this test")
    return PRIVATE
