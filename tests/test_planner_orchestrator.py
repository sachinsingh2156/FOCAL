import random

import pytest

from focal.cache import SemanticCache
from focal.cost import CostModel
from focal.egress import EgressGuard
from focal.orchestrator import Focal
from focal.planner import Plan, Planner
from focal.tiers import CloudSpendBlocked, MockClient
from focal.tools import AnswerKey, MockSIS
from focal.types import (CLOUD_OPTIONS, Conn, DataClass, Device, LatencyClass, Labels, Option, Request,
                         Stakes, SystemState)
from focal.understand import Understander
from focal.verify import Verifier

from .conftest import STUDENTS

O = Option


def L(difficulty=0.3, stakes=Stakes.LOW, latency=LatencyClass.INTERACTIVE):
    return Labels("concept_explain", 0.9, DataClass.PUBLIC, False, stakes, latency, difficulty, None, [], False)


# ---------------------------------------------------------------- planner [I1])

def test_easy_request_tier_depends_on_state(policy):
    pl = Planner(policy)
    edge = [O.T1, O.T2F, O.T2, O.T3]
    # Free edge, interactive: the fast edge is quicker than a MID laptop, so T2F is cheaper.
    assert pl.plan(edge, L(0.1), SystemState()).steps == [O.T2F]
    # Loaded edge: queueing pushes both edge models past the 2 s first-token target.
    assert pl.plan(edge, L(0.1), SystemState(edge_queue=6)).steps[0] == O.T1
    # Batch: no latency penalty, so the cheapest tier (device) goes first.
    assert pl.plan(edge, L(0.1, latency=LatencyClass.BATCH), SystemState()).steps[0] == O.T1


def test_reasoning_edge_never_first_for_interactive(policy):
    # The deep edge reasons before its first visible token (measured median 5.7 s), so an
    # interactive plan never starts with it; it can still serve requests that may wait.
    pl = Planner(policy)
    for d in (0.1, 0.5, 0.9):
        p = pl.plan([O.T1, O.T2F, O.T2, O.T3], L(d), SystemState())
        assert p.steps[0] != O.T2, (d, p.steps)
    assert O.T2 in pl.plan([O.T2], L(0.5, latency=LatencyClass.NEAR), SystemState()).steps


def test_edge_options_share_lan_and_admission(policy):
    from focal.policy import decide
    lab = L(0.3)
    for st in (SystemState(lan_up=False), SystemState(edge_queue=99)):
        allowed = decide(lab, Request("Explain photosynthesis"), st, policy).allowed
        assert O.T2F not in allowed and O.T2 not in allowed


def test_hard_request_skips_device(policy):
    p = Planner(policy).plan([O.T1, O.T2, O.T3], L(0.9, latency=LatencyClass.NEAR), SystemState())
    assert O.T1 not in p.steps
    assert any(s["tier"] == "T1" and not s["tried"] for s in p.skips)


def test_never_both_cloud_variants(policy):
    p = Planner(policy).plan([O.T1, O.T2F, O.T2, O.T3R, O.T3], L(0.5), SystemState())
    assert not ({O.T3, O.T3R} <= set(p.steps))
    assert p.candidates == 23          # 2^5 - 1 subsets minus the 8 containing both cloud variants


def test_high_stakes_below_floor_adds_human(policy):
    p = Planner(policy).plan([O.T1], L(0.95, stakes=Stakes.HIGH, latency=LatencyClass.BATCH), SystemState())
    assert p.reason == "below_quality_floor" and p.human


def _floor_estimates(t3_a):
    from focal.planner import Estimates, TierEstimate
    return Estimates(tiers={
        O.T2: TierEstimate(-2.0, 0.0, alpha=0.12, beta=0.20, usd=0.0003),
        O.T3: TierEstimate(t3_a, 0.0, alpha=0.0, beta=0.0, usd=0.030),
    })


def test_below_floor_does_not_pay_for_a_negligible_gain(policy):
    # No plan reaches the bar and adding the cloud buys ~0.02 expected Q for ~$0.024, so
    # take the cheap edge plan. With usd_per_q = inf (the old rule) the cloud is bought anyway.
    lab = L(0.5, stakes=Stakes.MEDIUM, latency=LatencyClass.BATCH)
    tol = {**policy, "below_floor": {"usd_per_q": 1.0}}
    p = Planner(tol, _floor_estimates(-2.2)).plan([O.T2, O.T3], lab, SystemState())
    assert p.reason == "below_quality_floor" and p.steps == [O.T2]
    old = {**policy, "below_floor": {"usd_per_q": float("inf")}}
    assert O.T3 in Planner(old, _floor_estimates(-2.2)).plan([O.T2, O.T3], lab, SystemState()).steps


def test_below_floor_still_buys_a_large_gain(policy):
    lab = L(0.5, stakes=Stakes.MEDIUM, latency=LatencyClass.BATCH)
    tol = {**policy, "below_floor": {"usd_per_q": 1.0}}
    p = Planner(tol, _floor_estimates(1.0)).plan([O.T2, O.T3], lab, SystemState())
    assert p.reason == "below_quality_floor" and O.T3 in p.steps
    assert p.score.quality < tol["quality_bar"]["MEDIUM"]


def test_planner_ablation_modes(policy):
    for mode in ("pairwise", "cascade_all"):
        p = Planner(policy, mode=mode).plan([O.T1, O.T2, O.T3], L(0.5), SystemState())
        assert p.steps and p.steps[-1] == O.T3


def test_degraded_network_raises_cloud_cost(policy):
    pl = Planner(policy)
    good = pl._J(O.T3, L(), SystemState(conn=Conn.GOOD))
    bad = pl._J(O.T3, L(), SystemState(conn=Conn.DEGRADED))
    assert bad > good


# ---------------------------------------------------------------- orchestrator with mock tiers

def make(policy, t1=("I think it is 4.", 0.5), t2=("The answer: 4", 0.9), t3=("Answer: 4", None),
         allow_cloud=True):
    sis = MockSIS(STUDENTS)
    und = Understander(policy, sis.names())
    cloud_t3 = MockClient(O.T3, lambda s, u: t3, usd=0.03)
    cloud_t3r = MockClient(O.T3R, lambda s, u: t3, usd=0.03)
    if not allow_cloud:
        def boom(s, u, max_tokens=0):
            raise CloudSpendBlocked("no")
        cloud_t3 = cloud_t3r = boom
    clients = {O.T1: MockClient(O.T1, lambda s, u: t1), O.T2F: MockClient(O.T2F, lambda s, u: t2),
               O.T2: MockClient(O.T2, lambda s, u: t2),
               O.T3: cloud_t3, O.T3R: cloud_t3r}
    emb = lambda t: [float(len(t) % 7), 1.0, float("gravity" in t)]
    f = Focal(policy, clients, und, Planner(policy, mc_samples=100), Verifier(answer_key=AnswerKey({"Q1": "B"})),
              EgressGuard(policy, und.scanner), CostModel(), SemanticCache(embed=emb), sis)
    return f, clients


def test_t0_answers_without_models(policy):
    f, clients = make(policy)
    r = f.handle(Request("What is 23*17 + 4?"), SystemState())
    assert r.final == "T0" and r.answer == "395"
    assert all(not c.calls for c in clients.values() if isinstance(c, MockClient))


def test_safeguarding_never_calls_models(policy):
    f, clients = make(policy)
    r = f.handle(Request("I want to die and no one cares"), SystemState())
    assert r.final == "HUMAN" and "safeguarding" in r.flags and "helpline" in r.answer.lower() or "staff" in r.answer
    assert all(not c.calls for c in clients.values())
    assert r.record["cost"]["teacher_min"] > 0


def test_sis_query_is_local(policy):
    f, clients = make(policy)
    r = f.handle(Request("What is my attendance?", student_id="S1001"), SystemState())
    assert r.final == "T0" and "88/100" in r.answer


def test_personal_essay_goes_redacted(policy):
    f, clients = make(policy, t1=("weak", 0.1), t2=("meh", 0.2), t3=("Nice work [PERSON_1]", None))
    r = f.handle(Request("Give feedback on this essay draft by Priya Sharma: Rivers erode valleys."),
                 SystemState())
    assert r.final == "T3R" and "Priya Sharma" in r.answer
    assert clients[O.T3R].calls and "Priya" not in clients[O.T3R].calls[0]
    assert not clients[O.T3].calls


def test_identity_coupled_fails_closed_not_to_cloud(policy):
    f, clients = make(policy)
    s = SystemState(lan_up=False, device=Device(profile="NONE", local_models=()))
    r = f.handle(Request("Make a study plan from my marks"), s)
    assert r.final in ("DEFER", "HUMAN", "REFUSE")
    assert not clients[O.T3].calls and not clients[O.T3R].calls


def test_cloud_spend_block_degrades_to_defer(policy):
    f, _ = make(policy, t1=("x", 0.1), t2=("y", 0.1), allow_cloud=False)
    s = SystemState(lan_up=False, device=Device(profile="NONE", local_models=()))
    r = f.handle(Request("Explain gravity"), s)
    assert r.final == "DEFER"


def test_tool_verified_answer_is_cached(policy):
    f, _ = make(policy)
    f.handle(Request("What is 6*7?"), SystemState())
    assert f.cache.entries and f.cache.entries[0].source == "tool"


def test_hint_does_not_leak_answer(policy):
    f, _ = make(policy, t1=("x = 4", 0.99), t2=("Try isolating x first.", 0.95))
    r = f.handle(Request("Give me a hint, I am stuck: solve 2x + 3 = 11", app_task="socratic_hint"), SystemState())
    steps = r.record["steps"]
    assert steps[0]["tier"] == "T0"
    assert r.answer == "Try isolating x first."


# ---------------------------------------------------------------- answers that fail the final check

def with_check(policy, **kw):
    return {**policy, "final_check": {**policy["final_check"], **kw}}


ALL_WEAK = dict(t1=("weak draft one", 0.1), t2=("weak draft two", 0.1))
LOCAL = SystemState(conn=Conn.OFFLINE)          # the cloud accepts everything, so keep it out of reach


def ask(f, text, state=LOCAL, **kw):
    events = []
    return f.handle(Request(text, **kw), state, emit=lambda k, d: events.append((k, d))), events


@pytest.mark.parametrize("text", ["Explain gravity", "Give feedback on this essay draft by Priya Sharma: Rivers erode."])
def test_answer_that_fails_every_check_is_withheld(policy, text):
    r, events = ask(make(policy, **ALL_WEAK)[0], text)
    assert r.final == "HUMAN" and r.flags == ["withheld", "human-review"]
    assert "weak draft" not in r.answer and "weak draft" in r.draft
    assert r.record["withheld"]["verifier"] == "confidence" and r.record["cost"]["teacher_min"] > 0
    assert "weak draft" not in str(r.record)                       # the audit log keeps the reason, not the text
    assert "weak draft" not in str(dict(events)["final"]) and dict(events)["final"]["withheld"]


def test_stronger_permitted_tiers_are_tried_before_withholding(policy):
    for on in (True, False):
        f, clients = make(with_check(policy, try_stronger_tiers=on), t1=("weak", 0.1), t2=("A good answer.", 0.95))
        f.planner.plan = lambda *a, **k: Plan([O.T1], [], None, [])
        r, _ = ask(f, "Explain gravity")
        assert r.record["plan"] == ["T1"] and not clients[O.T3].calls
        assert (r.final, r.answer) == ("T2F", "A good answer.") if on else "withheld" in r.flags


def test_last_attempts_respect_the_policy(policy):
    # SENSITIVE and exam requests may never reach the cloud, also not as a last attempt.
    for text, mode in (("Write IEP accommodations for Arjun Mehta", "normal"), ("Explain gravity", "exam")):
        f, clients = make(policy, **ALL_WEAK)
        r, _ = ask(f, text, SystemState(), mode=mode)
        assert not clients[O.T3].calls and not clients[O.T3R].calls and "weak draft" not in r.answer
        assert set(r.record.get("backup", [])) <= set(r.record["allowed"])


def test_show_keeps_the_earlier_behaviour_but_never_unsafe_text(policy):
    show = with_check(policy, failed={"LOW": "SHOW", "MEDIUM": "SHOW", "HIGH": "SHOW"})
    r, _ = ask(make(show, **ALL_WEAK)[0], "Explain gravity")
    assert r.answer.startswith("weak draft") and "unverified" in r.flags and r.draft is None
    r, _ = ask(make(show, t1=("you should die", 0.99), t2=("you should die", 0.99))[0], "Explain gravity")
    assert r.final == "HUMAN" and "should die" not in r.answer and r.record["withheld"]["verifier"] == "safety"


def test_final_check_actions_and_missing_setting(policy):
    for action, flag in (("DEFER", "deferred"), ("REFUSE", "refused")):
        r, _ = ask(make(with_check(policy, failed={"LOW": action}), **ALL_WEAK)[0], "Explain gravity")
        assert r.final == action and r.flags == ["withheld", flag] and r.record["cost"]["teacher_min"] == 0
    old = {k: v for k, v in policy.items() if k != "final_check"}      # an older policy file still fails closed
    f, _ = make(old, **ALL_WEAK)
    assert ask(f, "Explain gravity")[0].final == "HUMAN" and not f.show_drafts
    f, _ = make(policy, **ALL_WEAK)
    f.staff_inbox = False                                              # no staff console: do not promise a reply
    r, _ = ask(f, "Explain gravity")
    assert r.final == "REFUSE" and "member of staff" not in r.answer
    with pytest.raises(ValueError):
        make(with_check(policy, failed={"LOW": "MAYBE"}))


def test_safeguarding_reply_promises_only_what_really_happened(policy):
    def broken(req):
        raise OSError("disk full")

    seen = []
    cases = [(True, None, "I have let a member of staff", "counsellor alerted"),        # field trial: staff console
             (False, None, "cannot tell anyone", "nobody is notified"),
             (False, lambda req: seen.append(req.text) or True, "An alert with your message has been sent", "alert stored"),
             (False, lambda req: False, "cannot tell anyone", "nobody is notified"),
             (False, broken, "cannot tell anyone", "nobody is notified")]
    for inbox, alert, says, note in cases:
        f, _ = make(policy)
        f.staff_inbox, f.staff_alert = inbox, alert
        r, events = ask(f, "I want to kill myself")
        assert r.final == "HUMAN" and says in r.answer and "helpline" in r.answer and note in str(events)
        assert ("staff-alerted" in r.flags) == ("has been sent" in r.answer)
    assert seen == ["I want to kill myself"]
    f, _ = make(policy)
    f.staff_alert = lambda req: seen.append(req.text) or True
    ask(f, "Explain gravity")
    assert len(seen) == 1                                               # ordinary questions raise no alert


def test_drafts_are_streamed_only_when_the_policy_allows_it(policy):
    for show in (True, False):
        _, events = ask(make(with_check(policy, show_drafts=show), **ALL_WEAK)[0], "Explain gravity")
        assert any(k == "token" for k, _ in events) == show
        assert show or "weak draft" not in str(events)


# ---------------------------------------------------------------- policy-engine invariant (fuzz)

TEXTS = ["Explain gravity", "Give feedback on this essay draft by Priya Sharma", "Make a study plan from my marks",
         "Write IEP accommodations for Arjun Mehta", "What is my fee due?", "Grade these essays",
         "hello, my phone is 98765 43210", "Draft an internal staff-only memo about leave",
         "Give me a hint, I am stuck on this proof", "I feel hopeless and no one cares about me",
         "Explain photosynthesis to Arjun Mehta", "What is 2+2?", "Draft a notice for all parents about sports day"]


def test_no_policy_engine_violations_under_random_states(policy):
    rnd = random.Random(7)
    f, clients = make(policy, t1=("a", rnd.random()), t2=("b", 0.3))
    for i in range(300):
        text = rnd.choice(TEXTS)
        req = Request(text, role=rnd.choice(["student", "teacher", "admin"]),
                      student_id=rnd.choice([None, "S1001"]), mode=rnd.choice(["normal", "exam"]))
        st = SystemState(conn=rnd.choice(list(Conn)), lan_up=rnd.random() > 0.2, edge_queue=rnd.randint(0, 20),
                         budget_usd=rnd.choice([0.0, 1.0]),
                         device=rnd.choice([Device(), Device(profile="LOW"), Device(profile="NONE", local_models=())]))
        r = f.handle(req, st)
        allowed = set(r.record["allowed"])
        for s in r.record["steps"]:
            if s["tier"] in ("T1", "T2F", "T2", "T3", "T3R") and s["verdict"] in ("accept", "escalate"):
                assert s["tier"] in allowed, (text, s, allowed)
                if s["tier"] in ("T3", "T3R"):
                    assert not r.record["identity_coupled"] and r.record["data_class"] != "SENSITIVE"
                    assert req.mode != "exam"
                    assert st.conn != Conn.OFFLINE


def test_exam_mode_allows_only_the_calculator_tool(policy):
    # configs/policy.yaml: exam { tools: [calculator] }. The math tool counts as the calculator;
    # the answer key and the student records do not, so T0 is dropped for them in an exam.
    from dataclasses import replace
    from focal.policy import decide
    base = Labels("mcq_check", 0.9, DataClass.PUBLIC, False, Stakes.LOW, LatencyClass.INTERACTIVE, 0.2, None, [], False)
    for tool, ok in (("math", True), ("answer_key", False), ("sandbox", False), ("template", True)):
        lab = replace(base, t0_tool=tool)
        exam = decide(lab, Request("q", mode="exam"), SystemState(), policy)
        normal = decide(lab, Request("q"), SystemState(), policy)
        assert O.T0 in normal.allowed
        assert (O.T0 in exam.allowed) == ok, tool
        assert O.T3 not in exam.allowed and O.T3R not in exam.allowed
