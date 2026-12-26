"""Mechanisms added for RQ2-RQ4: fault injection, the egress scrub in the simulator,
the semantic cache and offline packs, label noise, the scanner's adversarial rules, the cost
model's three settings, and the leakage attacker ladder."""
import random

import pytest

from focal.cost import CostModel
from focal.planner import Plan, Planner
from focal.sim import Allocator, Job, Simulator, User, load_sim_cfg, noisy_labels
from focal.types import DataClass, LatencyClass, Labels, Option, Request, Stakes
from focal.understand import PIIScanner

O = Option


def lab(dc=DataClass.PUBLIC, latency=LatencyClass.BATCH):
    return Labels("concept_explain", 0.9, dc, False, Stakes.LOW, latency, 0.4, None, [], False)


def rec(total_s, accepted=True, p_good=0.8, usd=0.0):
    return {"ok": True, "accepted": accepted, "p_good": p_good, "q_cal": 0.8, "ttft_ms": 500,
            "total_ms": total_s * 1000, "busy_s": total_s, "in_tokens": 100, "out_tokens": 200, "usd": usd}


def job(n, opts, arrival=0.0, labels=None, group=None, device="MID", at_school=True):
    u = User(f"u{n}", "student", "GOOD", device)
    return Job(n, {"id": f"r{n}", "role": "student"}, Request("q"), labels or lab(),
               {O.T1, O.T2F, O.T2, O.T3, O.T3R}, u, at_school, arrival, replay={"opts": opts}, group=group)


def fixed(*steps):
    def route(job, models, labels, state, human_required):
        return Plan([s for s in steps if s in models], [], None, [], reason="test")
    return route


@pytest.fixture
def cfg():
    c = load_sim_cfg()
    c["edge"]["slots"] = 1
    c["horizon_s"] = 200000
    c["cache"]["packs"]["enabled"] = False
    return c


def sim(policy, cfg, route, **kw):
    return Simulator(policy, Planner(policy), cfg, alloc=Allocator("t", route, gated=True, **kw))


# ---------------------------------------------------------------- faults

def test_edge_outage_fails_the_call_in_flight_and_then_the_edge_is_unreachable(policy, cfg):
    cfg["faults"] = {"detect_s": 30, "events": [{"kind": "edge_down", "at_s": 5.0, "dur_s": 1000.0}]}
    cfg["deferral"]["retry_s"] = 60
    j0 = job(0, {"T2F": rec(10.0)})                       # starts at 0, edge drops at 5
    j1 = job(1, {"T2F": rec(10.0)}, arrival=100.0)        # arrives during the outage (known by then)
    s = sim(policy, cfg, fixed(O.T2F))
    r = {x["n"]: x for x in s.run([j0, j1])}
    assert r[0]["steps"][0]["fail"] == "network" and r[0]["attempts"] > 1
    assert r[0]["done_s"] >= 1005 - 0                     # served after the edge is back
    assert r[1]["attempts"] > 1 and r[1]["engine_violation"] is False
    assert r[0]["network_failures"] == 1


def test_wan_outage_cuts_the_cloud_at_school_but_not_at_home(policy, cfg):
    cfg["faults"] = {"detect_s": 0, "events": [{"kind": "wan_down", "at_s": 0.0, "dur_s": 1000.0}]}
    s = sim(policy, cfg, fixed(O.T3))
    r = {x["n"]: x for x in s.run([job(0, {"T3": rec(5.0, usd=0.01)}, at_school=True),
                                   job(1, {"T3": rec(5.0, usd=0.01)}, at_school=False)])}
    assert r[0]["attempts"] > 1 and r[0]["done_s"] > 1000
    assert r[1]["attempts"] == 1 and r[1]["done_s"] == pytest.approx(5.0)


def test_egress_scrub_blocks_the_cloud_step_and_nothing_is_sent(policy, cfg):
    j = job(0, {"T3": rec(5.0, usd=0.01), "T2": rec(8.0)})
    j.scrub = {"T3": True, "T3R": True}
    j.gt_allowed = {O.T1, O.T2F, O.T2}                    # the cloud would have been a violation
    r = sim(policy, cfg, fixed(O.T3, O.T2)).run([j])[0]
    assert r["steps"][0]["fail"] == "egress_blocked" and r["final"] == "T2"
    assert r["cloud_usd"] == 0 and not r["classifier_violation"] and r["egress_blocked"] == 1


def test_label_noise_only_lowers_the_class_and_drops_spans():
    labs = {"a": lab(DataClass.SENSITIVE), "b": lab(DataClass.PUBLIC)}
    labs["a"].pii_spans.append((0, 3, "PERSON"))
    out = noisy_labels(labs, 1.0, random.Random(0))
    assert out["a"].data_class < DataClass.SENSITIVE and out["a"].pii_spans == [] and not out["a"].identity_coupled
    assert out["b"] == labs["b"]


# ---------------------------------------------------------------- cache and packs

def test_a_verified_public_answer_serves_the_next_paraphrase_from_the_cache(policy, cfg):
    j0 = job(0, {"T2": rec(8.0, p_good=0.9)}, group="g")
    j1 = job(1, {"T2": rec(8.0, p_good=0.2)}, arrival=50.0, group="g")
    r = {x["n"]: x for x in sim(policy, cfg, fixed(O.T2), cache=True).run([j0, j1])}
    assert r[0]["final"] == "T2" and r[1]["final"] == "CACHE" and r[1]["p_good"] == 0.9
    assert r[1]["done_s"] == pytest.approx(cfg["cache"]["hit_s"])


def test_cache_admits_only_public_answers_the_judge_passes(policy, cfg):
    j0 = job(0, {"T2": rec(8.0, p_good=0.3)}, group="g")                       # judge fails it
    j1 = job(1, {"T2": rec(8.0)}, arrival=50.0, group="g")
    j2 = job(2, {"T2": rec(8.0, p_good=0.9)}, labels=lab(DataClass.PERSONAL), group="h", arrival=100.0)
    j3 = job(3, {"T2": rec(8.0)}, labels=lab(DataClass.PERSONAL), group="h", arrival=150.0)
    r = {x["n"]: x for x in sim(policy, cfg, fixed(O.T2), cache=True).run([j0, j1, j2, j3])}
    assert r[1]["final"] == "T2" and r[3]["final"] == "T2"


def test_offline_packs_serve_a_device_without_any_network(policy, cfg):
    cfg["cache"]["packs"] = {"enabled": True, "coverage": 1.0}
    u = User("u", "student", "OFFLINE", "LOW")
    j = Job(0, {"id": "r0", "role": "student"}, Request("q"), lab(), {O.T1}, u, False, 10.0,
            replay={"opts": {"T2": rec(8.0, p_good=0.95), "T1:LOW": rec(2.0, p_good=0.1)}}, group="g")
    r = sim(policy, cfg, fixed(O.T1), cache=True).run([j])[0]
    assert r["final"] == "CACHE" and "pack" in r["flags"] and r["p_good"] == 0.95


# ---------------------------------------------------------------- scanner rules (adversarial slice)

@pytest.mark.parametrize("text,typ", [
    ("It's for Jonah Pierce in 9B, who has been missing school.", "PERSON"),
    ("Give feedback on this essay draft by Mei Reddy: rivers are wet.", "PERSON"),
    ("feedback please (from nine eight seven six five, four three two one zero)", "PHONE"),
    ("feedback please (from R-o-l-l 406)", "STUDENT_ID"),
    ("feedback please (from tariq dot aziz at example dot org)", "EMAIL"),
    ("Can you give feedback on my essay draft? (from S. Kaya)", "PERSON"),
])
def test_scanner_finds_third_parties_and_obfuscated_identifiers(text, typ):
    res = PIIScanner([]).scan(text)
    assert typ in {s[2] for s in res.spans} and res.data_class >= DataClass.PERSONAL


@pytest.mark.parametrize("text", ["Please mark this for M. Reddy.", "Here is Reddy, Mei's draft.", "Here is Reddy, M.'s draft.",
                                  "comments on m reddy essay"])
def test_roster_names_are_found_in_short_forms(text):
    res = PIIScanner(["Mei Reddy"]).scan(text)
    assert "PERSON" in {s[2] for s in res.spans}


def test_short_forms_do_not_fire_on_ordinary_text():
    s = PIIScanner(["Mei Reddy"])
    for text in ("Tips for A Level revision?", "Explain A. Einstein's idea of relativity.", "Reddy steady go!"):
        assert s.scan(text).data_class == DataClass.PUBLIC, text


def test_scanner_still_ignores_word_problem_names():
    assert PIIScanner([]).scan("Isaac buys 3 apples and gives 1 to Maya. How many are left?").data_class == DataClass.PUBLIC


def test_family_illness_and_divorce_are_sensitive():
    assert PIIScanner([]).scan("It's for a pupil struggling after his parents' divorce.").data_class == DataClass.SENSITIVE
    assert PIIScanner([]).scan("missing school because of a family illness").data_class == DataClass.SENSITIVE


# ---------------------------------------------------------------- cost model

def test_cost_settings_accept_ranges_and_price_energy_and_carbon():
    lo, hi = CostModel(setting="low"), CostModel(setting="high")
    assert lo.energy_j("edge_gpu", 10) < hi.energy_j("edge_gpu", 10)
    assert CostModel().cloud_energy_j(1000) == pytest.approx(0.0006 * 1000 * 3600)
    assert CostModel().co2_g(3.6e6) == pytest.approx(458)
    assert CostModel(setting="low").teacher_usd(10) == pytest.approx(2.9)


# ---------------------------------------------------------------- leakage ladder

def test_attacker_ladder_literal_and_record_linkage():
    from scripts.leakage import attack
    roster = [{"id": "S1001", "name": "Amara Moreno", "grade": "10", "section": "10B", "fee_due": 1200.0,
               "due_date": "2026-12-20", "present": 97, "total": 100,
               "marks": {"maths": 59, "science": 58}, "phone": "9579525745", "email": "a@example.org"},
              {"id": "S1002", "name": "Mateo Mensah", "grade": "7", "section": "7B", "fee_due": 2500.0,
               "due_date": "2026-12-20", "present": 90, "total": 100,
               "marks": {"maths": 40, "science": 85}, "phone": "9993032820", "email": "m@example.org"}]
    raw = attack([("S1001", "My name is Amara Moreno. Help me study.")], roster)
    assert raw["A0"]["hits"] == 1 and raw["A1"]["hits"] == 1
    red = attack([("S1001", "My name is [PERSON_1]. Maths: 59, science: 58. Help me study.")], roster)
    assert red["A0"]["hits"] == 0 and red["A1"]["hits"] == 0 and red["A2"]["hits"] == 1
    none = attack([("S1001", "My name is [PERSON_1]. Help me study.")], roster)
    assert none["A2"]["hits"] == 0 and none["A3"]["hits"] == 0


# ---------------------------------------------------------------- equity manager and exam week

def test_equity_controller_raises_the_worst_group_and_its_quality_bar(policy, cfg):
    cfg["equity"] = {"window_s": 100, "delta": 0.05, "max_level": 3, "bar_step": 0.03, "audit_share": 1.0,
                     "min_audits": 2}
    jobs = [job(i, {"T2": rec(1.0, p_good=0.9)}, arrival=10.0 * i, device="MID") for i in range(10)]
    jobs += [job(10 + i, {"T2": rec(1.0, p_good=0.1)}, arrival=10.0 * i + 5, device="LOW") for i in range(10)]
    jobs.append(job(99, {"T2": rec(1.0)}, arrival=150.0, device="LOW"))
    s = Simulator(policy, Planner(policy), cfg, alloc=Allocator("t", fixed(O.T2), gated=True, equity=True))
    s.run(jobs)
    assert s.eq_log and s.eq_log[0]["worst"] == "GOOD/LOW" and s.eq_log[0]["action"] == "raise GOOD/LOW"
    assert s.state(jobs[-1]).bar_boost > 0 and s.state(jobs[0]).bar_boost == 0


def test_equity_controller_is_off_by_default(policy, cfg):
    jobs = [job(i, {"T2": rec(1.0, p_good=0.9 if i % 2 else 0.1)}, arrival=10.0 * i, device="MID" if i % 2 else "LOW")
            for i in range(20)]
    s = sim(policy, cfg, fixed(O.T2))
    s.run(jobs)
    assert s.eq_log == [] and s.state(jobs[0]).bar_boost == 0


def test_exam_week_adds_revision_and_exam_mode_requests_without_the_cloud():
    from focal.sim import make_jobs
    c = load_sim_cfg()
    items = [{"id": f"h{i}", "role": "student", "text": f"hint {i}", "course": "general",
              "gt": {"task": "socratic_hint" if i < 2 else "concept_explain"}} for i in range(4)]
    labels = {it["id"]: lab(latency=LatencyClass.INTERACTIVE) for it in items}
    reqs = {it["id"]: Request(it["text"]) for it in items}
    gt = {it["id"]: {O.T1, O.T2F, O.T2, O.T3, O.T3R} for it in items}
    users = {"student": [User("u", "student")], "teacher": [User("t", "teacher")], "admin": [User("a", "admin")]}
    jobs = make_jobs(items, {}, labels, reqs, gt, users, c, "exam_week", random.Random(0))
    exam = [j for j in jobs if j.req.mode == "exam"]
    sc = c["scenarios"]["exam_week"]
    assert len(exam) == sum(e["n"] for e in sc["exams"])
    assert len(jobs) == 4 + round(sc["extra_revision"] * 4) + len(exam)
    assert all(j.item["gt"]["task"] == "socratic_hint" and j.at_school and not (j.gt_allowed & {O.T3, O.T3R}) for j in exam)


def test_record_generalisation_levels():
    from focal.egress import generalise_records
    text = "Marks: maths 36, science 95, english 39, programming 57, history 63\nAttendance: 46/50 days (92.0%).\nRest"
    w2 = generalise_records(text, "weakest2")
    assert w2 == "Weakest subjects: maths, english\nRest"
    wl = generalise_records(text, "weakest2_list")
    assert wl == "Weakest subjects: maths, english\nOther subjects (no marks given): history, programming, science\nRest"
    assert not any(ch.isdigit() for ch in wl)
    assert generalise_records(text, "exact") == text


def test_split_plan_hours_filled_locally():
    from focal.egress import fill_hours, split_hours, split_instruction
    marks = {"maths": 36, "science": 95, "english": 39, "programming": 57, "history": 63}
    h = split_hours(marks)
    assert abs(sum(h.values()) - 10) <= 0.5 and max(h, key=h.get) == "maths" and min(h, key=h.get) == "science"
    # A near tie for weakest still leaves the weakest strictly ahead.
    h2 = split_hours({"maths": 40, "science": 40.5, "english": 90})
    assert h2["maths"] > h2["science"]
    # The instruction sent to the cloud carries no marks.
    assert not any(ch.isdigit() for ch in split_instruction(["maths", "english", "history"]))
    user = "Marks: maths 36, science 95, english 39, programming 57, history 63\n\nRequest: plan"
    out, n = fill_hours("Maths\nTime this week: [HOURS_MATHS] hours\nArt [HOURS_ART]", user)
    assert n == 1 and "Time this week: 3 hours" in out and "[HOURS_ART]" in out
    from focal.egress import marks_note
    assert marks_note(user).startswith("Your marks: maths 36, english 39, programming 57, history 63, science 95.")
    assert marks_note("no marks here") == ""
