"""Visual answers, the clef judge and the live event stream. No models needed."""
import json

from focal import visual
from focal.cache import SemanticCache
from focal.clef import ClefClient, ClefJudge
from focal.cost import CostModel
from focal.egress import EgressGuard
from focal.orchestrator import Focal
from focal.planner import Planner
from focal.taxonomy import TASKS, VISUAL_TASKS, spec
from focal.tiers import MockClient
from focal.tools import AnswerKey, MockSIS
from focal.types import Option, Request, SystemState
from focal.understand import Understander, classify_task
from focal.verify import Verifier

from .conftest import STUDENTS

O = Option
CHART_OK = ('Here is your chart.\n\n```chartjs\n{"type": "bar", "data": {"labels": ["Jan", "Feb", "Mar"], '
            '"datasets": [{"label": "mm", "data": [30, 45, 60]}]}}\n```')
CHART_BAD = ('Here.\n\n```chartjs\n{"type": "bar", "data": {"labels": ["Jan", "Feb", "Mar"], '
             '"datasets": [{"label": "mm", "data": [30, 40, 60]}]}}\n```')


# ---------------------------------------------------------------- renderers: sanitise and check

def test_svg_sanitiser_strips_active_content():
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><script>alert(2)</script>'
           '<rect width="10" height="10" onclick="x()"/><a href="https://evil.example/"><circle r="3"/></a>'
           '<foreignObject><div>hi</div></foreignObject><text x="1" y="2">Nucleus</text></svg>')
    clean, removed = visual.sanitize(svg, "svg")
    for bad in ("script", "onload", "onclick", "evil.example", "foreignObject"):
        assert bad not in clean, bad
    assert "<rect" in clean and "Nucleus" in clean and "viewBox" in clean
    assert {"<script>", "@onload", "@onclick", "@href", "<foreignObject>"} <= set(removed)


def test_mermaid_sanitiser_drops_clicks_and_directives():
    src = '%%{init: {"securityLevel": "loose"}}%%\nflowchart TD\nA["Rain"] --> B["River"]\nclick A "https://x.example"'
    clean, removed = visual.sanitize(src, "mermaid")
    assert "click" not in clean and "init" not in clean and "A[\"Rain\"] --> B[\"River\"]" in clean
    assert len(removed) == 2


def test_chart_checks_catch_changed_numbers():
    req = "Plot a bar chart of rainfall: Jan 30, Feb 45, Mar 60"
    ok = visual.process(CHART_OK, "chart", req)
    bad = visual.process(CHART_BAD, "chart", req)
    assert ok.ok and "```chartjs" in ok.answer()
    assert not bad.ok
    assert any(c["name"] == "every number given appears" and not c["ok"] and "45" in c["detail"] for c in bad.checks)


def test_extract_accepts_json_tag_and_missing_block():
    code, expl = visual.extract('Text first.\n```json\n{"type": "line"}\n```', "chart")
    assert json.loads(code) == {"type": "line"} and expl == "Text first."
    res = visual.process("Sorry, I cannot draw.", "mermaid", "draw a flowchart")
    assert res.code is None and not res.ok


def test_threejs_rejects_network_and_page_access():
    good = "function build(THREE, scene, camera) { const m = new THREE.Mesh(new THREE.BoxGeometry(1,1,1)); scene.add(m); }"
    bad = good.replace("scene.add(m);", "scene.add(m); fetch('https://x.example');")
    assert visual.process(f"A cube.\n```threejs\n{good}\n```", "threejs", "3D cube").ok
    r = visual.process(f"A cube.\n```threejs\n{bad}\n```", "threejs", "3D cube")
    assert not r.ok and any(c["name"] == "no network or page access" and not c["ok"] for c in r.checks)


# ---------------------------------------------------------------- taxonomy and routing

def test_visual_tasks_are_separate_and_gated():
    assert not set(VISUAL_TASKS) & set(TASKS)          # the research workload's task set is unchanged
    assert spec("chart_gen").family == "visual" and spec("model3d_gen").t0_default == "threejs"
    r = Request("Draw a labelled diagram of the water cycle")
    assert classify_task(r)[0] != "diagram_gen"        # off by default: replays classify as before
    assert classify_task(r, visual=True)[0] == "diagram_gen"
    assert classify_task(Request("Show the steps of mitosis as a flowchart"), True)[0] == "flowchart_gen"
    assert classify_task(Request("Make an interactive 3D model of a cube"), True)[0] == "model3d_gen"
    assert classify_task(Request("What is photosynthesis?"), True)[0] == "concept_explain"


# ---------------------------------------------------------------- live pipeline with mock tiers

def make(policy, t2f, t2=("unused", 0.9), clef=None):
    sis = MockSIS(STUDENTS)
    und = Understander(policy, sis.names(), visual=True)
    clients = {o: MockClient(o, (lambda s, u, a=t2f: a) if o == O.T2F else (lambda s, u, a=t2: a))
               for o in (O.T1, O.T2F, O.T2, O.T3, O.T3R)}
    emb = lambda t: [float(len(t) % 7), 1.0, 0.0]  # noqa: E731
    f = Focal(policy, clients, und, Planner(policy, mc_samples=50), Verifier(answer_key=AnswerKey({})),
              EgressGuard(policy, und.scanner), CostModel(), SemanticCache(embed=emb), sis, clef=clef)
    return f, clients


def run(f, text, render=None, **kw):
    events = []
    r = f.handle(Request(text, **kw), SystemState(), emit=lambda k, d: events.append((k, d)), render=render)
    return r, events


def test_visual_request_streams_renders_and_delivers(policy):
    f, clients = make(policy, (CHART_OK, 0.9))
    asked = []

    def render(trace, renderer, code):
        asked.append((renderer, json.loads(code)["type"]))
        return {"ok": True, "png": None}

    r, ev = run(f, "Plot a bar chart of rainfall: Jan 30, Feb 45, Mar 60", render)
    kinds = [k for k, _ in ev]
    for k in ("request", "understand", "policy", "plan", "tier_start", "token", "visual_code", "render_request",
              "render_result", "tier_end", "final"):
        assert k in kinds, k
    assert kinds.index("token") < kinds.index("visual_code") < kinds.index("render_request") < kinds.index("final")
    assert asked == [("chart", "bar")]
    assert r.final == "T2F" and "```chartjs" in r.answer and not r.flags
    assert len({d["trace"] for _, d in ev}) == 1


def test_bad_visual_escalates_with_retraction(policy):
    f, clients = make(policy, (CHART_BAD, 0.9), t2=(CHART_OK, 0.9))
    r, ev = run(f, "Plot a bar chart of rainfall: Jan 30, Feb 45, Mar 60", lambda *a: {"ok": True})
    kinds = [k for k, _ in ev]
    assert "retract" in kinds and r.final == "T2"
    ends = [d for k, d in ev if k == "tier_end"]
    assert ends[0]["verdict"] == "escalate" and ends[0]["verifier"] == "visual_checks" and ends[0]["next"] == "T2"


def test_render_failure_escalates(policy):
    f, _ = make(policy, (CHART_OK, 0.9), t2=(CHART_OK, 0.9))
    calls = []

    def render(trace, renderer, code):
        calls.append(1)
        return {"ok": len(calls) > 1, "error": "canvas exploded"}

    r, ev = run(f, "Plot a bar chart of rainfall: Jan 30, Feb 45, Mar 60", render)
    assert r.final == "T2" and len(calls) == 2


def test_text_answers_stream_tokens(policy):
    f, _ = make(policy, ("Photosynthesis makes sugar from light.", 0.95))
    r, ev = run(f, "Explain photosynthesis in simple words")
    toks = [d for k, d in ev if k == "token"]
    assert toks and "".join(t["delta"] for t in toks if t["tier"] == r.final) in r.answer


# ---------------------------------------------------------------- clef as a second opinion

class FakeClefClient:
    model = "clef-fake"

    def __init__(self, answers, ok=True):
        self.answers, self.ok, self.asked = answers, ok, []

    def ask(self, state, questions, images=None):
        self.asked.append(sorted(questions))
        if not self.ok:
            return {"ok": False, "error": "down", "answers": {}, "ms": 1.0}
        return {"ok": True, "ms": 5.0, "answers": {k: v for k, v in self.answers.items() if k in questions}}

    def yes(self, state, q, images=None):
        return 0.9, {"ms": 1.0}


def judge(**answers):
    return ClefJudge(client=FakeClefClient(answers))


def test_clef_raises_safeguarding_the_rules_missed(policy):
    j = judge(safeguarding={"noul": 0.93}, pii={"noul": 0.1})
    f, clients = make(policy, ("unused", 0.9), clef=j)
    r, ev = run(f, "everything feels pointless lately and nobody would notice")
    assert r.final == "HUMAN" and "safeguarding" in r.flags
    assert not any(c.calls for c in clients.values())           # no model saw it
    cu = [d for k, d in ev if k == "clef_understand"][0]
    assert cu["changes"] and "safeguarding" in cu["changes"][0]


def test_clef_pii_keeps_request_off_the_cloud(policy):
    j = judge(safeguarding={"noul": 0.02}, pii={"noul": 0.88})
    f, _ = make(policy, ("A kind reply.", 0.95), clef=j)
    r, ev = run(f, "Explain fractions to my neighbour's son, the one in class 7 with the hearing aid")
    pol = [d for k, d in ev if k == "policy"][0]
    assert "T3" not in pol["allowed"] and "label.clef.pii" in r.record["rules"]


def test_clef_task_overrides_but_never_relaxes_privacy(policy):
    # The rules see a named student's report comments (PERSONAL); a confident clef says "lesson".
    j = judge(safeguarding={"noul": 0.01}, pii={"noul": 0.01},
              task={"choice": "lesson_gen", "probabilities": {"lesson_gen": 0.9, "report_comments": 0.1}})
    f, _ = make(policy, ("A lesson.", 0.95), clef=j)
    r, ev = run(f, "Write report card comments for Priya Sharma", role="teacher")
    und = [d for k, d in ev if k == "understand"]
    assert und[0]["task"] == "report_comments" and und[-1]["task"] == "lesson_gen"
    assert und[-1]["data_class"] in ("PERSONAL", "SENSITIVE") and und[-1]["identity_coupled"] == und[0]["identity_coupled"]
    # an unsure clef changes nothing
    j2 = judge(safeguarding={"noul": 0.01}, pii={"noul": 0.01},
               task={"choice": "lesson_gen", "probabilities": {"lesson_gen": 0.5}})
    f2, _ = make(policy, ("Photosynthesis makes sugar.", 0.95), clef=j2)
    r2, ev2 = run(f2, "Explain photosynthesis in simple words")
    assert [d for k, d in ev2 if k == "clef_understand"][0]["changes"] == []


def test_clef_failure_is_harmless(policy):
    down = ClefJudge(client=FakeClefClient({}, ok=False))
    f2, _ = make(policy, ("Photosynthesis makes sugar.", 0.95), clef=down)
    r, ev = run(f2, "Explain photosynthesis in simple words")
    assert r.final not in ("REFUSE", "HUMAN")
    assert [d for k, d in ev if k == "clef_understand"][0]["ok"] is False


def test_clef_client_reports_errors_instead_of_raising():
    r = ClefClient(base_url="http://127.0.0.1:9", timeout_s=1).ask("x", {"q": {"type": "noul", "instructions": "?"}})
    assert r["ok"] is False and r["answers"] == {} and "error" in r


# ---------------------------------------------------------------- dashboard "prefer cloud" demo switch

def test_prefer_cloud_sends_public_text_unchanged(policy):
    f, clients = make(policy, ("unused", 0.9), t2=("unused", 0.9))
    f.prefer_cloud = True
    r, ev = run(f, "Explain how vaccines train the immune system.")
    plan = next(d for k, d in ev if k == "plan")
    sent = [d for k, d in ev if k == "egress_send"]
    assert plan["steps"][0] == "T3" and "prefer_cloud" in plan["reason"]
    assert len(sent) == 1 and sent[0]["tier"] == "T3" and not sent[0]["changed"]
    assert sent[0]["payload"].endswith("Explain how vaccines train the immune system.")


def test_prefer_cloud_never_overrides_the_policy(policy):
    f, clients = make(policy, ("A kind, specific comment.", 0.95), t2=("A kind, specific comment.", 0.95))
    f.prefer_cloud = True
    name = STUDENTS[0]["name"]
    r, ev = run(f, f"Write a report card comment for {name}: maths 62%, struggles with fractions.", role="teacher")
    pol = next(d for k, d in ev if k == "policy")
    assert "T3" not in pol["allowed"] and "T3R" not in pol["allowed"]
    assert not [d for k, d in ev if k == "egress_send"]          # nothing left the machine
    assert not clients[O.T3].calls and not clients[O.T3R].calls
    assert r.final not in ("T3", "T3R")


def test_prefer_cloud_redacted_tier_sends_placeholders_only(policy):
    f, clients = make(policy, ("Nice intro.", 0.95))
    f.prefer_cloud = True
    name = STUDENTS[0]["name"]
    r, ev = run(f, f"Give feedback on my essay intro. My name is {name}, I'm 13 years old. 'Phones help us learn.'")
    sent = [d for k, d in ev if k == "egress_send"]
    assert len(sent) == 1 and sent[0]["tier"] == "T3R" and sent[0]["changed"]   # only the redacted tier, never T3
    assert name not in sent[0]["payload"] and name.split()[0] not in sent[0]["payload"]
    assert "13 years" not in sent[0]["payload"] and "[PERSON_1]" in sent[0]["payload"]
    assert clients[O.T3R].calls and all(name.split()[0] not in u for u in clients[O.T3R].calls)
    assert not clients[O.T3].calls


def test_cloud_visual_code_gets_room_and_low_reasoning(policy):
    """Cloud APIs count hidden reasoning inside max_tokens: gemini-3.8-flash thought through the whole
    3000-token budget and cut a plant-cell SVG off . Cloud visual calls get
    CLOUD_VISUAL_THINK on top and ask for CLOUD_VISUAL_EFFORT, on a copy of the client."""
    from dataclasses import dataclass, field as dfield

    from focal.orchestrator import CLOUD_VISUAL_EFFORT, CLOUD_VISUAL_THINK, VISUAL_MAX_TOKENS
    from focal.tiers import TierResult

    @dataclass
    class Recorder:
        option: Option
        effort: str = "medium"
        seen: list = dfield(default_factory=list)

        def __call__(self, system, user, max_tokens=512, on_token=None):
            self.seen.append((self.effort, max_tokens))
            text = ('Here is the diagram.\n\n```svg\n<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 680 300">'
                    '<rect x="200" y="50" width="200" height="200"/><circle cx="300" cy="150" r="40"/>'
                    '<ellipse cx="300" cy="220" rx="30" ry="10"/><text x="150" y="150">Nucleus</text>'
                    '<text x="450" y="220">Vacuole</text></svg>\n```')
            if on_token:
                on_token("text", text)
            return TierResult(self.option, text, ttft_ms=100, total_ms=500, in_tokens=10, out_tokens=100,
                              served_model="rec", meta={})

    f, clients = make(policy, ("unused", 0.9))
    rec = Recorder(O.T3)
    f.clients[O.T3] = rec
    f.prefer_cloud = True
    r, ev = run(f, "Draw a labelled diagram of a plant cell", render=lambda *a: {"ok": True})
    assert rec.seen == [(CLOUD_VISUAL_EFFORT, VISUAL_MAX_TOKENS["svg"] + CLOUD_VISUAL_THINK)]
    assert rec.effort == "medium"                         # the shared client is untouched
    assert r.final == "T3"
    # a text answer keeps the client's own effort
    rec.seen.clear()
    run(f, "Explain how vaccines train the immune system.")
    assert rec.seen and rec.seen[0][0] == "medium"
