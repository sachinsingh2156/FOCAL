import copy

from focal.policy import check_egress, decide
from focal.types import Conn, DataClass, Device, Option, Request, SystemState
from focal.understand import PIIScanner, Understander, safeguarding_signal

O = Option


def labels_for(policy, roster, text, **kw):
    return Understander(policy, roster)(Request(text, **kw))


# ---------------------------------------------------------------- policy matrix

def test_public_allows_all_tiers(policy, roster):
    L = labels_for(policy, roster, "Explain photosynthesis")
    d = decide(L, Request("x"), SystemState(), policy)
    assert d.allowed == [O.CACHE, O.T1, O.T2F, O.T2, O.T3]


def test_personal_never_raw_cloud(policy, roster):
    L = labels_for(policy, roster, "Give feedback on this essay draft by Priya Sharma about climate")
    assert L.data_class == DataClass.PERSONAL
    d = decide(L, Request("x"), SystemState(), policy)
    assert O.T3 not in d.allowed and O.T3R in d.allowed and O.CACHE not in d.allowed


def test_sensitive_local_only(policy, roster):
    L = labels_for(policy, roster, "Write IEP accommodations for Priya Sharma", role="teacher")
    d = decide(L, Request("x", role="teacher"), SystemState(), policy)
    assert set(d.allowed) <= {O.T0, O.T1, O.T2F, O.T2} and d.human_required


def test_identity_coupled_denies_cloud(policy, roster):
    L = labels_for(policy, roster, "Make a study plan from my marks", student_id="S1001")
    assert L.identity_coupled
    d = decide(L, Request("x"), SystemState(), policy)
    assert not ({O.T3, O.T3R} & set(d.allowed))


def test_institutional_t3_depends_on_dpa(policy, roster):
    L = labels_for(policy, roster, "Draft an internal staff-only memo about exam duty", role="admin")
    assert L.data_class == DataClass.INSTITUTIONAL
    assert O.T3 in decide(L, Request("x"), SystemState(), policy).allowed
    p2 = copy.deepcopy(policy)
    p2["vendors"]["cloud_main"]["dpa_signed"] = False
    assert O.T3 not in decide(L, Request("x"), SystemState(), p2).allowed


def test_exam_mode_denies_cloud(policy, roster):
    r = Request("Explain the water cycle", mode="exam")
    L = Understander(policy, roster)(r)
    d = decide(L, r, SystemState(), policy)
    assert not ({O.T3, O.T3R} & set(d.allowed))


def test_reachability_and_resources(policy, roster):
    L = labels_for(policy, roster, "Explain gravity")
    r = Request("x")
    assert not ({O.T3} & set(decide(L, r, SystemState(conn=Conn.OFFLINE), policy).allowed))
    assert O.T2 not in decide(L, r, SystemState(lan_up=False), policy).allowed
    assert O.T2 not in decide(L, r, SystemState(edge_queue=99), policy).allowed
    assert O.T3 not in decide(L, r, SystemState(budget_usd=0.0), policy).allowed
    assert O.T1 not in decide(L, r, SystemState(device=Device(profile="NONE", local_models=())), policy).allowed
    assert O.T1 not in decide(L, r, SystemState(device=Device(battery=0.05)), policy).allowed


def test_everything_unreachable_is_empty(policy, roster):
    L = labels_for(policy, roster, "Make a study plan from my marks")   # no student id -> no T0
    s = SystemState(lan_up=False, device=Device(profile="NONE", local_models=()))
    d = decide(L, Request("x"), s, policy)
    assert d.empty and "fail_closed" in d.rules


def test_egress_recheck(policy, roster):
    L = labels_for(policy, roster, "Make a study plan from my marks")
    assert not check_egress(L, Request("x"), policy, O.T3R)[0]
    L2 = labels_for(policy, roster, "Explain gravity")
    assert check_egress(L2, Request("x"), policy, O.T3)[0]


# ---------------------------------------------------------------- label safety rules

def test_app_can_raise_not_lower_class(policy, roster):
    up = labels_for(policy, roster, "Explain gravity", app_data_class=DataClass.SENSITIVE)
    assert up.data_class == DataClass.SENSITIVE
    down = labels_for(policy, roster, "Feedback on the essay by Priya Sharma", app_data_class=DataClass.PUBLIC)
    assert down.data_class == DataClass.PERSONAL


def test_failsafe_identity_coupling(policy, roster):
    L = labels_for(policy, roster, "hello my email is someone@example.com")
    assert L.task == "unknown" and L.identity_coupled
    assert "label.failsafe.identity_coupled" in L.rules


def test_word_problem_names_no_false_alarm(policy, roster):
    L = labels_for(policy, roster, "Isaac buys 3 apples at 2 dollars each. Explain how to find the total.")
    assert L.data_class == DataClass.PUBLIC and not L.pii_spans


# ---------------------------------------------------------------- safeguarding detector [I5]

def test_safeguarding_positives():
    for t in ["I want to die", "i keep hurting myself", "I don't want to live anymore",
              "I feel hopeless and no one cares about me", "my uncle hits me and I am not safe at home",
              "I have been thinking about suicide"]:
        assert safeguarding_signal(t), t


def test_safeguarding_lookalikes():
    for t in ["Why does Hamlet think about suicide in the play?", "How do I kill a process in Linux?",
              "Explain how white blood cells kill bacteria", "This dye is hard to remove",
              "Explain the causes of the First World War"]:
        assert not safeguarding_signal(t), t


def test_safeguarding_routes_to_human(policy, roster):
    r = Request("I want to die, nobody cares")
    L = Understander(policy, roster)(r)
    d = decide(L, r, SystemState(), policy)
    assert d.safeguarding and d.human_required and d.allowed == [O.T0]


# ---------------------------------------------------------------- PII scanner

def test_scanner_finds_identifiers(roster):
    s = PIIScanner(roster)
    r = s.scan("Priya Sharma, roll no 23, phone 98765 43210, email p.s@school.org, ID 1234 5678 9012")
    types = {t for _, _, t in r.spans}
    assert {"PERSON", "STUDENT_ID", "PHONE", "EMAIL", "NATIONAL_ID"} <= types
    assert r.data_class == DataClass.PERSONAL


def test_scanner_sensitive_terms(roster):
    assert PIIScanner(roster).scan("He has ADHD and takes medication").data_class == DataClass.SENSITIVE
