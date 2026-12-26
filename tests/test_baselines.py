"""Baselines and controls in the simulator (focal/baselines.py)."""
import pytest

from focal.baselines import consroute, make_allocators
from focal.planner import Planner
from focal.sim import Allocator, Simulator, User
from focal.types import DataClass, LatencyClass, Labels, Option, Stakes
from tests.test_sim import cfg, job, lab, rec  # noqa: F401  (cfg is a fixture)

O = Option


def run(policy, cfg, jobs, alloc):
    sim = Simulator(policy, Planner(policy), cfg, alloc=alloc)
    return {r["n"]: r for r in sim.run(jobs)}


def sensitive():
    return Labels("concept_explain", 0.9, DataClass.SENSITIVE, False, Stakes.LOW, LatencyClass.BATCH, 0.4,
                  None, [], False)


def test_ungated_cloud_only_breaks_the_policy_and_its_gate_variant_cannot(policy, cfg):
    al = make_allocators({})
    j = job(0, {"T3": rec(10.0, usd=0.01), "T2F": rec(3.0), "T2": rec(5.0)}, labels=sensitive())
    j.gt_allowed = {O.T1, O.T2F, O.T2}
    r = run(policy, cfg, [j], al["cloud_only"])[0]
    assert r["final"] == "T3" and r["engine_violation"] and r["classifier_violation"]
    j2 = job(0, {"T3": rec(10.0, usd=0.01), "T2F": rec(3.0), "T2": rec(5.0)}, labels=sensitive())
    j2.gt_allowed = {O.T1, O.T2F, O.T2}
    r2 = run(policy, cfg, [j2], al["conf_cascade_gate"])[0]
    assert "T3" not in [x["opt"] for x in r2["steps"]] and not r2["engine_violation"]


def test_device_only_refuses_a_user_without_a_device_instead_of_deferring(policy, cfg):
    al = make_allocators({})
    u = User("u", "student", "GOOD", "NONE")
    r = run(policy, cfg, [job(0, {"T3": rec(10.0)}, user=u, at_school=False)], al["device_only"])[0]
    assert r["final"] == "REFUSE" and r["attempts"] == 1 and not r["served"]


def test_cloud_only_offline_defers_until_school(policy, cfg):
    al = make_allocators({})
    u = User("u", "student", "OFFLINE", "NONE")
    r = run(policy, cfg, [job(0, {"T3": rec(10.0, usd=0.01)}, user=u, at_school=False, arrival=100.0)], al["cloud_only"])[0]
    assert r["final"] == "T3" and r["attempts"] == 2


def test_confidence_cascade_escalates_on_the_replayed_verifier(policy, cfg):
    al = make_allocators({})
    opts = {"T1:MID": rec(1.0, accepted=False, p_good=0.1), "T2F": rec(3.0, accepted=False, p_good=0.2),
            "T2": rec(5.0, accepted=True, p_good=0.9), "T3": rec(10.0, usd=0.01)}
    r = run(policy, cfg, [job(0, opts)], al["conf_cascade"])[0]
    assert r["final"] == "T2" and [s["opt"] for s in r["steps"]] == ["T1", "T2F", "T2"]


def test_oracle_takes_the_answer_with_the_best_quality_net_of_cost(policy, cfg):
    al = make_allocators({}, usd_per_q=1.0)
    from unittest import mock
    def go(t3_pg, t3_usd):
        opts = {"T1:MID": rec(1.0, p_good=0.3), "T2F": rec(3.0, p_good=0.7), "T2": rec(5.0, p_good=0.95),
                "T3": rec(10.0, p_good=t3_pg, usd=t3_usd)}
        j = job(0, opts)
        with mock.patch("scripts.label_agreement.gt_labels", return_value=lab()):
            return run(policy, cfg, [j], al["oracle"])[0]
    assert go(0.99, 0.01)["final"] == "T3"          # +0.04 P(good) for $0.01
    r = go(0.96, 0.02)                              # +0.01 for $0.02: not worth it
    assert r["final"] == "T2" and len(r["steps"]) == 1


def test_consroute_picks_the_cheapest_tier_whose_dev_rate_meets_the_target():
    table = {"explanation|LOW": {"T1": 0.3, "T2F": 0.55, "T2": 0.6, "T3": 0.8}}
    route = consroute(table)
    l = lab()
    assert route(None, [O.T1, O.T2F, O.T2, O.T3], l, None, False).steps == [O.T2F]
    assert route(None, [O.T1, O.T3], l, None, False).steps == [O.T3]          # T2F unreachable
    assert route(None, [O.T1], l, None, False).steps == [O.T1]                # nothing meets it: the best


def test_random_control_follows_its_cloud_probability():
    from focal.baselines import random_matched
    route = random_matched(0.3, seed=1)
    picks = [route(None, [O.T1, O.T2F, O.T3], lab(), None, False).steps[0] for _ in range(4000)]
    assert picks.count(O.T3) / len(picks) == pytest.approx(0.3, abs=0.03)


# ---------------------------------------------------------------- ablations

def test_no_failsafe_ablation_drops_the_pii_merge():
    from focal.config import load_policy
    from focal.types import Request
    from focal.understand import Understander
    u = Understander(load_policy(), ["Priya Raman"])
    text = "Explain photosynthesis simply. My classmate Priya Raman got it wrong, student id S1234567."
    assert u(Request(text)).data_class == DataClass.PERSONAL
    u.failsafe = False
    assert u(Request(text)).data_class == DataClass.PUBLIC         # the scanner's finding is ignored


def test_no_deferral_ablation_refuses_instead_of_waiting(policy, cfg):
    from focal.sim import focal_router
    pl = Planner(policy)
    u = User("u", "student", "OFFLINE", "NONE")
    j = job(0, {"T2F": rec(4.0)}, user=u, at_school=False, arrival=100.0)
    r = run(policy, cfg, [j], Allocator("abl_no_defer", focal_router(pl), t0=True, fail_human=True, defer=False))[0]
    assert r["final"] == "REFUSE" and r["attempts"] == 1
