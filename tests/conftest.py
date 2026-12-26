import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal.config import load_policy  # noqa: E402
from focal.types import Option, Request  # noqa: E402

STUDENTS = [
    {"id": "S1001", "name": "Priya Sharma", "grade": "9", "section": "9A", "fee_due": 1200.0,
     "present": 88, "total": 100, "marks": {"maths": 72, "science": 64, "english": 81}},
    {"id": "S1002", "name": "Arjun Mehta", "grade": "9", "section": "9A", "fee_due": 0.0,
     "present": 95, "total": 100, "marks": {"maths": 91, "science": 85, "english": 77}},
]


@pytest.fixture
def policy():
    return load_policy()


@pytest.fixture
def roster():
    return [s["name"] for s in STUDENTS]


def req(text, **kw):
    return Request(text, **kw)
