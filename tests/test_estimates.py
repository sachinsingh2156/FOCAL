import json

import pytest

from focal.planner import Estimates, Planner
from focal.system import fitted_thresholds
from focal.types import Conn, DataClass, Device, LatencyClass, Labels, Option, Stakes, SystemState

FILE = {
    "fail_discount": 0.86,
    "estimates": {
        "T1:LOW|*": {"a": -1.0, "b": 0.0, "alpha": 0.5, "beta": 0.2, "q_good": 0.9, "q_bad": 0.4},
        "T1:MID|*": {"a": 0.0, "b": 0.0, "alpha": 0.4, "beta": 0.3, "q_good": 0.9, "q_bad": 0.5},
        "T1:MID|generation": {"a": -3.0, "b": 0.9, "alpha": 0.5, "beta": 0.2, "q_good": 0.7, "q_bad": 0.4},
        "T2|*": {"a": 0.2, "b": 0.0, "alpha": 0.7, "beta": 0.3, "q_good": 0.9, "q_bad": 0.5},
    },
    "thresholds": {"T1:LOW": {"explanation": 0.62}, "T1:MID": {"explanation": 0.72}, "T2": {"grading": 0.9}},
}


def test_load_cells_and_fallbacks(tmp_path):
    p = tmp_path / "est.json"
    p.write_text(json.dumps(FILE))
    est = Estimates.load(p)
    assert est.fail_discount == 0.86
    # family cell, then tier pooled cell, then prior
    assert est.te(Option.T1, "generation", "MID").a == -3.0
    assert est.te(Option.T1, "writing", "MID").a == 0.0
    assert est.te(Option.T1, "writing", "LOW").a == -1.0
    assert est.te(Option.T2F, "writing").a == Estimates().tiers[Option.T2F].a
    assert est.te(Option.T1, "generation", "MID").usd == Estimates().tiers[Option.T1].usd     # money from priors
    assert est.p(Option.T1, 0.5, "generation", "MID") < est.p(Option.T1, 0.5, "explanation", "MID")


def test_planner_uses_family_and_profile(tmp_path):
    p = tmp_path / "est.json"
    p.write_text(json.dumps(FILE))
    pl = Planner({"quality_bar": {"LOW": 0.7, "MEDIUM": 0.8, "HIGH": 0.9},
                  "latency": {"INTERACTIVE": {"ttft_s": 2.0, "done_s": 20.0}, "BATCH": {"done_s": 14400.0}, "epsilon": 0.05}},
                 Estimates.load(p), mc_samples=50)
    lab = lambda task: Labels(task, 0.9, DataClass.PUBLIC, False, Stakes.LOW, LatencyClass.BATCH, 0.5, None, [], False)  # noqa: E731
    gen = pl.score([Option.T1], lab("lesson_gen"), SystemState())
    expl = pl.score([Option.T1], lab("concept_explain"), SystemState())
    assert gen.quality < expl.quality
    low = pl.score([Option.T1], lab("concept_explain"), SystemState(device=Device(profile="LOW")))
    assert low.quality < expl.quality


def test_fitted_thresholds_pick_t1_profile(tmp_path):
    p = tmp_path / "est.json"
    p.write_text(json.dumps(FILE))
    assert fitted_thresholds(p, "MID")[(Option.T1, "explanation")] == 0.72
    assert fitted_thresholds(p, "LOW")[(Option.T1, "explanation")] == 0.62
    assert fitted_thresholds(p, "MID")[(Option.T2, "grading")] == 0.9
    assert fitted_thresholds(p, "MID")[(Option.T2F, "explanation")] == 0.65          # default kept


# ---------------------------------------------------------------- latency cells (tier × family)

def _lat_est():
    est = Estimates()
    est.lat_cells = {"T2F|*": (0.4, 6.0, 0.9), "T2F|grading": (0.5, 2.0, 0.3), "T2F|generation": (0.4, 24.0, 0.4),
                     "T3|*": (11.0, 15.0, 0.4), "T3|explanation": (11.0, 14.0, 0.3)}
    return est


def test_latency_uses_family_cell_then_tier_cell_then_prior():
    est = _lat_est()
    s = SystemState()
    assert est.latency(Option.T2F, s, "grading")[:3] == (0.5, 2.0, 0.3)
    assert est.latency(Option.T2F, s, "writing")[:3] == (0.4, 6.0, 0.9)          # no cell: tier cell
    assert est.latency(Option.T2, s, "grading")[:2] == Estimates().lat["T2"]     # no cells at all: prior
    assert est.latency(Option.T3R, s, "explanation")[:3] == (11.0, 14.0, 0.3)    # T3R shares T3's cells


def test_edge_wait_uses_tier_service_and_cloud_scales_with_connectivity():
    from focal.types import Conn
    est = _lat_est()
    # 8 waiting requests, 4 slots, tier median 6 s: 12 s wait, whatever this request's family.
    assert est.latency(Option.T2F, SystemState(edge_queue=8), "grading")[3] == 12.0
    assert est.latency_mean(Option.T2F, SystemState(edge_queue=8), "grading") == (12.5, 14.0)
    assert est.latency(Option.T3, SystemState(conn=Conn.DEGRADED), "explanation")[:2] == (11.0 * 1.5 + 1, 14.0 * 1.5 + 1)


def test_planner_latency_check_follows_the_family():
    est = _lat_est()
    from focal.config import load_policy
    pl = Planner(load_policy(), est, mc_samples=400)
    def lab(task):
        return Labels(task, 0.9, DataClass.PUBLIC, False, Stakes.LOW, LatencyClass.INTERACTIVE, 0.3, None, [], False)
    short = pl.score([Option.T2F], lab("short_answer_grading"), SystemState())   # grading: 2 s median
    long_ = pl.score([Option.T2F], lab("lesson_gen"), SystemState())        # generation: 24 s median
    assert short.p_done_ok > 0.99 and long_.p_done_ok < 0.5


def test_fit_latency_cells_falls_back_floors_and_shrinks():
    import math
    from focal.planner import LAT_MIN_N, LAT_SIG_MIN, fit_latency_cells
    times = {"T2F|grading": [(0.5, 2.0)] * 30,                                   # constant: spread 0
             "T2F|writing": [(0.5, 8.0)] * (LAT_MIN_N - 1),                     # too few answers
             "T2F|generation": [(0.4, t) for t in (10.0, 20.0, 40.0) * 10]}
    cells = fit_latency_cells(times)
    assert "T2F|writing" not in cells and cells["T2F|*"][3] == 30 + LAT_MIN_N - 1 + 30
    tier_sig = cells["T2F|*"][2]
    g = cells["T2F|grading"]
    assert g[1] == 2.0 and LAT_SIG_MIN <= g[2] < tier_sig                         # pulled up from 0, below the tier
    raw = math.sqrt(sum((math.log(t) - math.log(20.0)) ** 2 for t in (10.0, 20.0, 40.0)) / 3)
    assert min(raw, tier_sig) <= cells["T2F|generation"][2] <= max(raw, tier_sig)


def test_task_cells_are_fitted_where_a_task_has_enough_answers_and_used_first():
    from focal.planner import LAT_MIN_N, fit_latency_cells, fit_latency_samples
    times = {"T3|explanation|concept_explain": [(10.0, 12.0)] * 20,
             "T3|explanation|unknown": [(12.0, 30.0)] * 20,
             "T3|explanation|doc_qa": [(9.0, 11.0)] * (LAT_MIN_N - 1)}          # too few: family cell
    cells = fit_latency_cells(times)
    assert "T3|explanation|doc_qa" not in cells and cells["T3|explanation"][3] == 40 + LAT_MIN_N - 1
    assert cells["T3|explanation|unknown"][1] == 30.0 and cells["T3|*"][3] == cells["T3|explanation"][3]
    assert set(fit_latency_samples(times)) == set(cells)
    est = Estimates()
    est.lat_cells = {k: tuple(v[:3]) for k, v in cells.items()}
    s = SystemState()
    assert est.latency(Option.T3, s, "explanation", "unknown")[1] == 30.0
    assert est.latency(Option.T3, s, "explanation", "doc_qa")[1] == cells["T3|explanation"][1]
    assert est.latency(Option.T3, s, "explanation")[1] == cells["T3|explanation"][1]


def test_latency_is_drawn_from_the_measured_histogram():
    import random
    from focal.types import Conn
    est = _lat_est()
    est.lat_samples = {"T2F|routing": [(0.3, 10.0), (0.4, 12.0)], "T3|*": [(10.0, 14.0)]}
    rng = random.Random(0)
    draws = {est.sample_latency(Option.T2F, SystemState(), "routing", rng) for _ in range(50)}
    assert draws == {(0.3, 10.0), (0.4, 12.0)}                                   # only measured pairs
    q = est.sample_latency(Option.T2F, SystemState(edge_queue=4), "routing", rng)
    assert round(q[0] - 6.0, 6) in (0.3, 0.4)                                    # plus the queue wait (4 × 6 s / 4)
    assert est.sample_latency(Option.T3, SystemState(conn=Conn.DEGRADED), "exact", rng) == (16.0, 22.0)


def test_fit_latency_samples_keeps_evenly_ranked_real_pairs():
    from focal.planner import fit_latency_samples
    v = [(0.1 * i, float(i)) for i in range(1, 101)]
    s = fit_latency_samples({"T2|exact": v}, k=5)["T2|exact"]
    assert len(s) == 5 and s[0][1] == 1.0 and s[-1][1] == 100.0                  # spans the whole range
    assert all(tuple(x) in {(round(a, 3), b) for a, b in v} for x in s)


# ---------------------------------------------------------------- online latency refresh

def test_drift_factor_starts_at_one_and_follows_slower_calls_with_shrinkage():
    import math
    from focal.planner import DRIFT_N0
    est = _lat_est()
    s = SystemState()
    assert est.latency(Option.T3, s, "explanation")[1] == 14.0                    # no evidence yet
    for _ in range(10):
        est.observe_latency(Option.T3, Conn.GOOD, "explanation", None, 14.0 * 1.3)   # 30% slower
    k = math.exp(math.log(1.3) * 10 / (10 + DRIFT_N0))
    assert est.latency(Option.T3, s, "explanation")[1] == pytest.approx(14.0 * k)
    assert est.latency(Option.T3, s, "generation")[1] == pytest.approx(15.0 * k)   # the whole tier
    assert est.latency(Option.T2F, s, "grading")[1] == 2.0                         # other tiers untouched


def test_drift_normalises_cloud_calls_for_the_link_and_ignores_devices():
    est = _lat_est()
    for _ in range(40):                                  # 14 s on GOOD = 14 × 2 + 3 s on INTERMITTENT
        est.observe_latency(Option.T3R, Conn.INTERMITTENT, "explanation", None, 14.0 * 2 + 3)
        est.observe_latency(Option.T1, Conn.GOOD, "explanation", None, 99.0)
    assert est.drift_factor("T3") == pytest.approx(1.0)
    assert est.drift_factor("T1:MID") == 1.0


def test_drift_scales_histogram_draws_and_edge_queue_wait_and_can_be_turned_off():
    import random
    est = _lat_est()
    est.lat_samples = {"T2F|routing": [(0.5, 10.0)]}
    for _ in range(1000):
        est.observe_latency(Option.T2F, Conn.GOOD, "routing", None, 20.0)      # twice the histogram
    k = est.drift_factor("T2F")
    assert 1.98 < k < 2.0                                                      # 1,000 calls: almost no shrinkage
    ttft, done = est.sample_latency(Option.T2F, SystemState(edge_queue=4), "routing", random.Random(0))
    assert done == pytest.approx(6.0 * k + 10.0 * k)                           # queue wait scales too
    est.drift = None
    est.observe_latency(Option.T2F, Conn.GOOD, "routing", None, 20.0)
    assert est.sample_latency(Option.T2F, SystemState(), "routing", random.Random(0)) == (0.5, 10.0)


def test_task_drift_is_learned_on_top_of_the_tier_drift():
    from focal.planner import DRIFT_N0
    est = _lat_est()
    s = SystemState()
    for _ in range(40):
        est.observe_latency(Option.T3, Conn.GOOD, "explanation", "concept_explain", 14.0)        # on time
        est.observe_latency(Option.T3, Conn.GOOD, "explanation", "unknown", 14.0 * 1.5)          # slower
    tier, unk, ce = est.drift_factor("T3"), est.drift_factor("T3", "unknown"), est.drift_factor("T3", "concept_explain")
    assert ce < tier < unk < 1.5
    assert unk > 1.5 ** (40 / (40 + DRIFT_N0)) - 0.01                    # mostly its own evidence
    assert est.drift_factor("T3", "doc_qa") == pytest.approx(tier)       # no calls of its own: the tier's
    assert est.latency(Option.T3, s, "explanation", "unknown")[1] == pytest.approx(14.0 * unk)
