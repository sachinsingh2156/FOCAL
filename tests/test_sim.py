"""Discrete-event simulator mechanics (focal/sim.py) on synthetic cases."""
import pytest

from focal.planner import Plan, Planner
from focal.sim import Job, Simulator, User, load_sim_cfg, sla_hit
from focal.types import DataClass, LatencyClass, Labels, Option, Request, Stakes

O = Option


def lab(latency=LatencyClass.INTERACTIVE, stakes=Stakes.LOW, task="concept_explain"):
    return Labels(task, 0.9, DataClass.PUBLIC, False, stakes, latency, 0.4, None, [], False)


def rec(total_s, ttft_s=0.5, accepted=True, p_good=0.8, usd=0.0):
    return {"ok": True, "accepted": accepted, "p_good": p_good, "q_cal": 0.8, "ttft_ms": ttft_s * 1000,
            "total_ms": total_s * 1000, "busy_s": total_s, "in_tokens": 100, "out_tokens": 200, "usd": usd}


def job(n, opts, user=None, at_school=True, arrival=0.0, labels=None):
    u = user or User(f"u{n}", "student", "GOOD", "MID")
    return Job(n, {"id": f"r{n}", "role": "student"}, Request("q"), labels or lab(),
               {O.T1, O.T2F, O.T2, O.T3, O.T3R}, u, at_school, arrival, replay={"opts": opts})


def fixed(*steps, speculative=False):
    def route(job, models, labels, state, human_required):
        return Plan(list(steps), [], None, [], speculative=speculative, reason="test")
    return route


@pytest.fixture
def cfg():
    c = load_sim_cfg()
    c["edge"]["slots"] = 1
    c["horizon_s"] = 200000
    return c


def run(policy, cfg, jobs, router):
    sim = Simulator(policy, Planner(policy), cfg, router=router)
    return {r["n"]: r for r in sim.run(jobs)}


def test_edge_requests_queue_for_a_slot(policy, cfg):
    jobs = [job(i, {"T2F": rec(10.0)}) for i in range(3)]
    r = run(policy, cfg, jobs, fixed(O.T2F))
    assert [round(r[i]["edge_wait_s"]) for i in range(3)] == [0, 10, 20]
    assert [round(r[i]["done_s"]) for i in range(3)] == [10, 20, 30]
    assert r[2]["ttft_s"] == pytest.approx(20.5)


def test_device_time_comes_from_tokens_and_profile_speed(policy, cfg):
    sp = cfg["device_speed"]["LOW"]
    u = User("u", "student", "GOOD", "LOW")
    r = run(policy, cfg, [job(0, {"T1:LOW": rec(1.0)}, user=u)], fixed(O.T1))[0]
    want = 100 / sp["prefill_tps"]["central"] + 200 / sp["decode_tps"]["central"]
    assert r["done_s"] == pytest.approx(want)


def test_link_drop_fails_the_cloud_call_bills_the_part_run_and_defers(policy, cfg):
    u = User("u", "student", "INTERMITTENT", "NONE", down=[(5.0, 50.0)])
    j = job(0, {"T3": rec(20.0, ttft_s=8.0, usd=0.02)}, user=u, at_school=False)
    r = run(policy, cfg, [j], fixed(O.T3))[0]
    assert r["attempts"] == 2 and r["final"] == "T3"
    assert r["steps"][0]["fail"] == "network"
    # INTERMITTENT scales the 20 s call to 20 × 2 + 3 = 43 s. Two calls are billed: the 5 s the
    # first ran before the drop (5/43 of $0.02), and all of the retry after the link is back.
    assert r["cloud_usd"] == pytest.approx(0.02 * 5 / 43 + 0.02)
    assert r["done_s"] == pytest.approx(50.0 + 20.0 * 2.0 + 3.0)    # INTERMITTENT latency scaling


def test_offline_student_without_a_device_waits_for_school(policy, cfg):
    u = User("u", "student", "OFFLINE", "NONE")
    r = run(policy, cfg, [job(0, {"T2F": rec(4.0)}, user=u, at_school=False, arrival=100.0)], fixed(O.T2F))[0]
    assert r["attempts"] == 2 and r["final"] == "T2F" and r["at_school"]
    assert r["done_s"] == pytest.approx(cfg["next_day_school_s"] - 100.0 + 4.0)


def test_speculative_second_step_is_cancelled_and_billed_for_what_it_ran(policy, cfg):
    j = job(0, {"T2F": rec(4.0, accepted=True), "T3": rec(20.0, usd=0.04)})
    r = run(policy, cfg, [j], fixed(O.T2F, O.T3, speculative=True))[0]
    assert r["final"] == "T2F" and r["done_s"] == pytest.approx(4.0)
    assert [s["fail"] for s in r["steps"]] == [None, "cancelled"]
    assert r["cloud_usd"] == pytest.approx(0.04 * 4.0 / 20.0)


def test_escalation_follows_the_replayed_verifier(policy, cfg):
    j = job(0, {"T2F": rec(4.0, accepted=False, p_good=0.1), "T2": rec(8.0, accepted=True, p_good=0.9)})
    r = run(policy, cfg, [j], fixed(O.T2F, O.T2))[0]
    assert r["final"] == "T2" and r["p_good"] == 0.9 and r["done_s"] == pytest.approx(12.0)


def test_router_outside_the_policy_engine_is_counted_as_a_violation(policy, cfg):
    sens = Labels("concept_explain", 0.9, DataClass.SENSITIVE, False, Stakes.LOW, LatencyClass.BATCH, 0.4,
                  None, [], False)
    j = job(0, {"T3": rec(10.0, usd=0.01)}, labels=sens)
    j.gt_allowed = {O.T1, O.T2F, O.T2}
    r = run(policy, cfg, [j], fixed(O.T3))[0]       # a cloud-only baseline ignores the policy
    assert r["engine_violation"] and r["classifier_violation"]


def test_sla_hit_uses_the_policy_targets(policy):
    base = {"latency_class": "INTERACTIVE", "ttft_s": 1.0, "done_s": 10.0}
    assert sla_hit(base, policy)
    assert not sla_hit({**base, "ttft_s": 3.0}, policy)
    assert not sla_hit({**base, "done_s": 25.0}, policy)
    assert sla_hit({"latency_class": "BATCH", "ttft_s": None, "done_s": 3600.0}, policy)
