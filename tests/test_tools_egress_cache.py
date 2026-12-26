import pytest

from focal import tools
from focal.cache import SemanticCache
from focal.cost import CostModel
from focal.egress import EgressBlocked, EgressGuard, hard_scrub, redact, restore
from focal.types import DataClass, Option, Request, TierResult
from focal.understand import PIIScanner, Understander

from .conftest import STUDENTS


# ---------------------------------------------------------------- T0 tools

def test_safe_arith():
    assert tools.safe_arith("23*17 + 4") == 395
    assert tools.safe_arith("2^10") == 1024
    for bad in ["__import__('os')", "a + 1", "9**99999", "1/0", "(lambda: 1)()"]:
        with pytest.raises(tools.ToolError):
            tools.safe_arith(bad)


def test_math_intents():
    assert tools.run_math(tools.math_intent("What is 12 * 12?")) == "144"
    assert tools.run_math(tools.math_intent("Solve 2x + 3 = 11")) == "x = 4"
    assert tools.run_math(tools.math_intent("differentiate x^3 + 2x")) == "3*x^2 + 2"
    assert tools.run_math(tools.math_intent("factor x^2 - 9")) == "(x - 3)*(x + 3)"
    assert tools.run_math(tools.math_intent("Is x = 5 a correct solution to 2x + 3 = 11?")).startswith("No")
    assert tools.math_intent("Explain why the sky is blue") is None
    assert tools.math_intent("solve __import__('os').system('ls') = 1") is None


def test_equivalence_guards_sign():
    assert tools.equivalent("1/2", "0.5")
    assert not tools.equivalent("3", "-3")


def test_sandbox():
    code = "def add(a, b):\n    return a + b"
    assert tools.run_code(code, "assert add(2, 3) == 5")["passed"]
    assert not tools.run_code(code, "assert add(2, 3) == 6")["passed"]
    r = tools.run_code("while True: pass", "", timeout_s=1.0)
    assert not r["passed"]


def test_sis_and_answer_key():
    sis = tools.MockSIS(STUDENTS)
    assert "1200.00" in sis.answer("fee", "S1001")
    assert "88/100" in sis.answer("attendance", "S1001")
    assert sis.answer("timetable", "S1001", "tuesday").startswith("Tuesday")
    assert tools.sis_intent("when is my fee due?")[0] == "fee"
    k = tools.AnswerKey({"Q1": "B", "Q2": "3/4"})
    assert k.check("Q1", "b") and k.check("Q2", "0.75") and not k.check("Q2", "0.7")
    assert k.check("Q9", "x") is None


# ---------------------------------------------------------------- egress guard

def test_redact_restore_roundtrip():
    text = "Priya Sharma (roll no 23) is 14 years old. Priya Sharma wrote this essay."
    spans = PIIScanner(["Priya Sharma"]).scan(text).spans
    r = redact(text, spans)
    assert "Priya" not in r.text and "roll no 23" not in r.text and "14 years" not in r.text
    assert r.text.count("[PERSON_1]") == 2 and "a teenager" in r.text
    assert restore("Well done, [PERSON_1].", r.mapping) == "Well done, Priya Sharma."


def test_hard_scrub_blocks_leftovers():
    s = PIIScanner(["Priya Sharma"])
    assert hard_scrub("Priya Sharma said hi", s, []) == ["ROSTER_NAME"]
    assert "EMAIL" in hard_scrub("write to a@b.com", s, [])
    assert hard_scrub("[PERSON_1] said hi", s, []) == []


class Recorder:
    def __init__(self):
        self.sent = []

    def __call__(self, system, user):
        self.sent.append(user)
        return TierResult(Option.T3R, "Good work, [PERSON_1]. Improve your conclusion.")


def test_egress_t3r_redacts_and_restores(policy):
    und = Understander(policy, ["Priya Sharma"])
    r = Request("Give feedback on this essay draft by Priya Sharma: Rivers shape valleys over time.")
    L = und(r)
    g = EgressGuard(policy, und.scanner)
    rec = Recorder()
    out = g.send(Option.T3R, L, r, "sys", r.text, rec)
    assert "Priya" not in rec.sent[0]
    assert "Priya Sharma" in out.text
    assert g.records[-1]["status"] == "sent" and "PERSON" in g.records[-1]["redacted"]


def test_egress_blocks_policy_and_partial_names(policy):
    und = Understander(policy, ["Priya Sharma"])
    r = Request("Make a study plan from my marks", student_id="S1001")
    with pytest.raises(EgressBlocked):
        EgressGuard(policy, und.scanner).send(Option.T3R, und(r), r, "sys", r.text, Recorder())
    # A PUBLIC-labelled payload that still holds a roster name is stopped by the hard scrub.
    r2 = Request("Explain gravity")
    L2 = und(r2)
    with pytest.raises(EgressBlocked):
        EgressGuard(policy, und.scanner).send(Option.T3, L2, r2, "sys", "Explain gravity to Priya Sharma", Recorder())


# ---------------------------------------------------------------- cache

def fake_embed(text):
    words = text.lower().replace("?", "").split()
    vocab = ["photosynthesis", "explain", "what", "is", "solve", "x", "gravity", "plants"]
    return [float(w in words) for w in vocab] + [0.01]


def test_cache_admission_scope_and_guard():
    c = SemanticCache(embed=fake_embed, threshold=0.9)
    assert not c.put("explain photosynthesis", "a", DataClass.PERSONAL, "tool", "bio")
    assert not c.put("explain photosynthesis", "a", DataClass.PUBLIC, "model_confidence", "bio")
    assert c.put("explain photosynthesis", "ans", DataClass.PUBLIC, "teacher", "bio")
    assert c.get("explain photosynthesis?", "bio").answer == "ans"
    assert c.get("explain photosynthesis", "physics") is None          # scope
    c.put("solve x = 3", "x=3", DataClass.PUBLIC, "tool", "math")
    assert c.get("solve x = -3", "math") is None                       # numeric guard
    e = c.get("explain photosynthesis", "bio")
    assert c.audit_queue(1)[0].id == e.id
    c.invalidate(e.id)
    assert c.get("explain photosynthesis", "bio") is None


def test_cache_ttl():
    c = SemanticCache(embed=fake_embed, ttl_s=10)
    c.put("explain gravity", "g", DataClass.PUBLIC, "tool", "phy", now=0)
    assert c.get("explain gravity", "phy", now=5) is not None
    assert c.get("explain gravity", "phy", now=11) is None


# ---------------------------------------------------------------- cost model

def test_local_cost_positive_and_ordered():
    vals = [CostModel(setting=s).local_usd_per_busy_s("edge_gpu") for s in ("low", "central", "high")]
    assert 0 < vals[0] < vals[1] < vals[2]
    priced = CostModel().price(TierResult(Option.T2, "x", meta={"busy_s": 2.0}))
    assert priced["local_usd"] > 0 and priced["energy_j"] == 2.0 * CostModel()._v(CostModel().cfg["hardware"]["edge_gpu"]["power_w"])


def test_lowercase_transcript_names_are_redacted_and_scrubbed(policy):
    # Found by the cloud pilot dry run: ASR transcripts are lowercase, and the case-sensitive
    # roster match let "kwame diallo" through a T3R payload.
    from focal.egress import EgressGuard, hard_scrub
    from focal.types import Request, TierResult
    from focal.understand import Understander
    und = Understander(policy, roster=["Kwame Diallo"])
    text = ("Transcribe and clean up this parent-teacher meeting recording: teacher good morning "
            "thank you for coming to discuss kwame  diallo's progress")
    req = Request(text, role="teacher")
    lab = und(req)
    assert any(s[2] == "PERSON" for s in lab.pii_spans)
    assert hard_scrub("notes on KWAME DIALLO", und.scanner, []) == ["ROSTER_NAME"]
    sent = []
    g = EgressGuard(policy, und.scanner)
    res = g.send(Option.T3R, lab, req, "sys", text,
                 lambda s, u: (sent.append(u), TierResult(Option.T3R, "Summary for [PERSON_1].", ok=True))[1])
    assert "kwame" not in sent[0].lower() and "diallo" not in sent[0].lower()
    assert "kwame  diallo" in res.text


def test_cloud_api_error_is_a_failed_result_not_a_crash(tmp_path, monkeypatch):
    # Found in the pilot: a 429 (free-tier quota) raised out of the client; it must be a
    # runtime failure the verifier rejects, and it must not be cached.
    from focal.tiers import CloudClient

    def boom(*_a, **_k):
        raise RuntimeError("429 rate limit")

    c = CloudClient(cache_dir=tmp_path, allow_spend=True)
    monkeypatch.setattr(c, "_live", boom)
    r = c("sys", "Explain photosynthesis.", max_tokens=64)
    assert not r.ok and "429" in r.meta["error"]
    assert not list(tmp_path.glob("*.json"))


def test_t3r_study_plan_uses_split_plan(policy):
    # 8 Dec 2026 (evening): when a school enables T3R for study plans, the cloud gets the generalised
    # payload plus hours placeholders; the hours and the marks line are added locally.
    import copy
    from dataclasses import replace
    from focal.understand import Understander
    pol = copy.deepcopy(policy)
    pol["identity_coupled"]["deny"] = []     # the school's opt-in; the default keeps plans local
    und = Understander(pol, ["Priya Sharma"])
    text = ("Marks: maths 36, science 95, english 39, programming 57, history 63\n\n"
            "Request: Make me a study plan for this week")
    req = Request(text, student_id="S1001")
    lab = und(req)
    lab = replace(lab, task="study_plan")
    sent = []
    reply = "### Maths\nTime this week: [HOURS_MATHS] hours\n### Science\nTime this week: [HOURS_SCIENCE] hours"
    g = EgressGuard(pol, und.scanner)
    res = g.send(Option.T3R, lab, req, "sys", text,
                 lambda s, u: (sent.append(u), TierResult(Option.T3R, reply, ok=True))[1])
    assert not any(ch.isdigit() for ch in sent[0]) and "[HOURS_<SUBJECT>]" in sent[0]
    assert res.text.startswith("Your marks: maths 36, english 39,")
    assert "Time this week: 3 hours" in res.text and "Time this week: 0.5 hours" in res.text
