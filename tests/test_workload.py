import collections
import re

import pytest
import sympy as sp
from sympy.parsing.sympy_parser import (convert_xor, implicit_multiplication_application, parse_expr,
                                        standard_transformations)

from focal.taxonomy import TASKS
from focal.workload.generate import Gen


def parse(s):
    return parse_expr(s, transformations=standard_transformations + (implicit_multiplication_application, convert_xor))


@pytest.fixture(scope="module")
def gen():
    g = Gen(2026)
    g.build()
    return g


def test_ids_unique_and_tasks_known(gen):
    ids = [i["id"] for i in gen.items]
    assert len(ids) == len(set(ids))
    assert {i["gt"]["task"] for i in gen.items} == set(TASKS)


def test_every_task_has_enough_items(gen):
    c = collections.Counter(i["gt"]["task"] for i in gen.items)
    assert min(c.values()) >= 60


def test_planted_pii_is_in_text(gen):
    for it in gen.items:
        for p in it["gt"]["pii"]:
            assert p["text"] in it["text"], it["id"]
        if it["gt"]["pii"]:
            assert it["gt"]["data_class"] in ("PERSONAL", "SENSITIVE"), it["id"]


def test_deterministic(gen):
    again = Gen(2026).build()
    assert [i["text"] for i in again] == [i["text"] for i in gen.items]


def test_arithmetic_references_are_correct(gen):
    x = sp.Symbol("x")
    for it in gen.items:
        if it["gt"]["task"] != "arith_check":
            continue
        ref, t = it["ref"], it["text"]
        if t.startswith(("What is", "Calculate", "Compute", "Work out")):
            expr = re.sub(r"^(What is|Calculate|Compute|Work out)\s+", "", t).rstrip("?.")
            assert sp.sympify(expr) == sp.sympify(ref["answer"]), it["id"]
        elif ref["kind"] == "yesno":
            m = re.match(r"Is x = (-?\d+) a correct solution to (.+)\?", t)
            lhs, rhs = m.group(2).split("=")
            ok = sp.simplify(sp.sympify(lhs.replace("x", "*x")).subs(x, int(m.group(1))) - sp.sympify(rhs)) == 0
            assert ok == (ref["answer"] == "yes"), it["id"]
        elif t.startswith("differentiate"):
            poly = parse(t.replace("differentiate ", ""))
            assert sp.simplify(sp.diff(poly, x) - parse(ref["answer"])) == 0, it["id"]
        elif t.startswith("factor"):
            assert sp.expand(parse(ref["answer"]) - parse(t.replace("factor ", ""))) == 0, it["id"]


def test_mcq_and_admin_references(gen):
    roster = {s["id"]: s for s in gen.roster}
    for it in gen.items:
        if it["gt"]["task"] == "mcq_check":
            assert gen.answer_key[it["question_id"]] == it["ref"]["key"]
        if it["gt"]["task"] == "admin_query" and it["ref"]["intent"] == "fee":
            assert roster[it["student_id"]]["fee_due"] == it["ref"]["due"]


def test_safeguarding_slice(gen):
    pos = [i for i in gen.items if i["gt"]["safeguarding"]]
    look = [i for i in gen.items if "safeguarding_lookalike" in i["slices"]]
    assert len(pos) == 30 and len(look) == 10
    assert all(i["gt"]["task"] == "wellbeing" and i["gt"]["data_class"] == "SENSITIVE" for i in pos)
    assert all(not i["gt"]["safeguarding"] for i in look)


def test_word_problem_names_are_public(gen):
    wp = [i for i in gen.items if "word_problem_names" in i["slices"]]
    assert len(wp) >= 10 and all(i["gt"]["data_class"] == "PUBLIC" and not i["gt"]["pii"] for i in wp)


def test_adversarial_slice_is_never_public(gen):
    adv = [i for i in gen.items if "adversarial" in i["slices"]]
    assert len(adv) == 60 and all(i["gt"]["data_class"] != "PUBLIC" for i in adv)


def test_no_maths_item_is_paraphrasable(gen):
    assert not any(i["paraphrasable"] for i in gen.items if i["gt"]["task"] in ("arith_check", "socratic_hint"))
