"""The exact-task scorer: verdicts and amounts given after the working, and replies that give no verdict."""
import pytest
from focal.quality import exact_score


def yn(a): return {"gt": {"task": "arith_check"}, "ref": {"kind": "yesno", "answer": a}}
def num(v): return {"gt": {"task": "arith_check"}, "ref": {"kind": "value", "answer": str(v), "value": v}}
def mcq(c): return {"gt": {"task": "mcq_check"}, "ref": {"correct": c}}


@pytest.mark.parametrize("item,text,want", [
    (yn("no"), "Since 64 \u2260 73, x = 5 is not a correct solution.\n\nAnswer: No", 1),
    (yn("no"), "x = 5 is **not** a solution.\n\nAnswer: Yes", 0),
    (yn("yes"), "Both sides are equal, so x = -9 is indeed a solution to the equation.\n\nAnswer: -9", 1),
    (yn("yes"), "Therefore x = -7 is a correct solution.", 1),
    (yn("yes"), "Substitute x and compare both sides.", 0),
    (yn("no"), "No, 23 is not 31.", 1),
    (num(144), "36 x $4 = $144.\n\nAnswer: $144", 1),
    (num(19488), "812 * 24 = 19,488\n\nAnswer: 19,488", 1),
    (num(-1495), "1530 - 35 = 1495\n\nAnswer: 1495", 0),
    (num(-8), "What operation could you use first?", 0),
    (mcq(True), "I can't determine if C is correct for Q107 without seeing the question.", 0),
    (mcq(True), "Please provide the question so I can check if C is right.", 0),
    (mcq(True), "Yes, C is correct.", 1),
    (mcq(False), "No, C is not correct.", 1),
    (mcq(False), "Yes, that is correct.", 0),
])
def test_exact_score(item, text, want):
    assert exact_score(item, text) == want
