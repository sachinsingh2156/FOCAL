"""Chat mode: conversation history, whole-conversation privacy and chat storage.
No models needed: mock tiers."""
from focal.dashboard.server import merged_labels
from focal.dashboard.store import Store, title_from
from focal.types import Option, Request, SystemState

from .conftest import STUDENTS
from .test_visual_clef import make

O = Option
NAME = STUDENTS[0]["name"]


def chat(policy, answer=("A clear answer.", 0.95), prefer_cloud=True):
    f, clients = make(policy, answer, t2=answer)
    f.chat = True
    f.prefer_cloud = prefer_cloud
    return f, clients


def ask(f, text, history=(), labels=None, cancel=None, **kw):
    events = []
    r = f.handle(Request(text, history=list(history), context_labels=labels, **kw), SystemState(),
                 emit=lambda k, d: events.append((k, d)), cancel=cancel)
    return r, events


def first(ev, kind):
    return next(d for k, d in ev if k == kind)


def cloud_payloads(ev, clients):
    return [d["payload"] for k, d in ev if k == "egress_send"] + clients[O.T3].calls + clients[O.T3R].calls


# ---------------------------------------------------------------- history goes with the message

def test_follow_up_carries_the_conversation(policy):
    f, clients = chat(policy)
    hist = [{"role": "user", "content": "Why do we have seasons on Earth?"},
            {"role": "assistant", "content": "Because Earth's axis is tilted by about 23.5 degrees."}]
    r, ev = ask(f, "And why are they reversed in the southern hemisphere?", hist)
    p = first(ev, "prompt")
    assert p["history_turns"] == 2 and p["history_left_out"] == 0
    assert p["user"].startswith("Conversation so far:") and "axis is tilted" in p["user"]
    sent = first(ev, "egress_send")
    assert sent["tier"] == "T3" and "Why do we have seasons" in sent["payload"]   # public: sent as written


def test_long_history_keeps_the_newest_turns(policy):
    f, clients = chat(policy)
    hist = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i} " + "x" * 3000} for i in range(20)]
    r, ev = ask(f, "Summarise what we discussed.", hist)
    p = first(ev, "prompt")
    assert 0 < p["history_turns"] < 20 and p["history_left_out"] == 20 - p["history_turns"]
    assert "turn 19" in p["user"] and "turn 0 " not in p["user"]


# ---------------------------------------------------------------- privacy of the whole conversation

def test_personal_data_earlier_in_the_chat_never_reaches_the_cloud(policy):
    """The new message is harmless; the name is in the history. It must not leave as written."""
    f, clients = chat(policy)
    hist = [{"role": "user", "content": f"My name is {NAME} and I'm 13. Can you check my essay intro?"},
            {"role": "assistant", "content": f"Sure, {NAME.split()[0]}. Your intro is clear."}]
    r, ev = ask(f, "What should I improve next?", hist)
    ctx = first(ev, "context")
    assert "PERSON" in ctx["history_pii"]
    assert [d for k, d in ev if k == "understand"][-1]["data_class"] != "PUBLIC"
    for payload in cloud_payloads(ev, clients):
        assert NAME not in payload and NAME.split()[0] not in payload
    assert not clients[O.T3].calls                                   # never the unredacted cloud tier


def test_labels_from_earlier_turns_are_sticky(policy):
    f, clients = chat(policy)
    r, ev = ask(f, "Explain photosynthesis simply.", [{"role": "user", "content": "hi"}],
                labels={"data_class": "SENSITIVE", "identity_coupled": False, "safeguarding": False, "task": None})
    pol = first(ev, "policy")
    assert "T3" not in pol["allowed"] and "T3R" not in pol["allowed"]
    assert "context.sticky.SENSITIVE" in [d for k, d in ev if k == "understand"][-1]["rules"]
    assert not cloud_payloads(ev, clients)


def test_identity_coupling_and_safeguarding_carry_forward(policy):
    f, clients = chat(policy)
    r, ev = ask(f, "Make it shorter.", [{"role": "user", "content": "hi"}],
                labels={"data_class": "PERSONAL", "identity_coupled": True, "safeguarding": False, "task": "report_comment"})
    assert first(ev, "policy")["allowed"] and not [a for a in first(ev, "policy")["allowed"] if a in ("T3", "T3R")]
    r2, ev2 = ask(f, "Can you explain fractions?", [{"role": "user", "content": "hi"}],
                  labels={"data_class": "PUBLIC", "identity_coupled": False, "safeguarding": True, "task": None})
    assert [d for k, d in ev2 if k == "understand"][-1]["data_class"] == "SENSITIVE"
    assert not cloud_payloads(ev2, clients)


def test_short_follow_up_takes_the_previous_task(policy):
    f, clients = chat(policy)
    r, ev = ask(f, "make it shorter", [{"role": "user", "content": "Explain photosynthesis."},
                                       {"role": "assistant", "content": "Plants make food from light."}],
                labels={"data_class": "PUBLIC", "identity_coupled": False, "safeguarding": False, "task": "concept_explain"})
    lab = [d for k, d in ev if k == "understand"][-1]
    assert lab["task"] == "concept_explain" and "context.task_from_previous.concept_explain" in lab["rules"]


def test_conversation_labels_only_get_stricter():
    prior = {"data_class": "SENSITIVE", "identity_coupled": True, "safeguarding": True, "task": "essay_feedback"}
    now = merged_labels(prior, {"data_class": "PUBLIC", "identity_coupled": False, "safeguarding": False, "task": "unknown"})
    assert now == prior
    up = merged_labels({"data_class": "PUBLIC"}, {"data_class": "PERSONAL", "task": "concept_explain"})
    assert up["data_class"] == "PERSONAL" and up["task"] == "concept_explain"


# ---------------------------------------------------------------- cloud switch and stop

def test_cloud_switched_off_plans_locally_instead_of_deferring(policy):
    f, clients = chat(policy)
    for o in (O.T3, O.T3R):
        clients[o].allow_spend = False
    r, ev = ask(f, "Write an essay on the causes of the First World War.")
    assert set(first(ev, "prompt")["cloud_off"]) == {"T3"}
    assert "T3" not in first(ev, "plan")["steps"] and not [d for k, d in ev if k == "egress_send"]
    assert r.final not in ("DEFER", "T3", "T3R") and r.answer


def test_stop_keeps_the_partial_answer(policy):
    # the mock streams its whole answer as one token; the user presses stop as soon as anything arrives
    f2, _ = chat(policy, answer=("A long answer that the user stops.", 0.95), prefer_cloud=False)
    seen, events = [], []

    def emit(k, d):
        events.append((k, d))
        if k == "token":
            seen.append(d)
    r2 = f2.handle(Request("Explain the water cycle in detail."), SystemState(), emit=emit, cancel=lambda: bool(seen))
    assert "stopped" in r2.flags
    assert first(events, "final")["flags"] == r2.flags
    assert any(k == "tier_end" and d["verdict"] == "stopped" for k, d in events)


# ---------------------------------------------------------------- storage is per browser

def test_store_keeps_each_browser_to_its_own_chats(tmp_path):
    s = Store(tmp_path / "chats.db")
    c = s.new_conversation("browserA", title_from("Why do we have seasons? " * 10))
    assert len(c["title"]) <= 60
    u = s.add_message(c["id"], "user", "Why do we have seasons?")
    a = s.add_message(c["id"], "assistant", "", trace="t1", meta={"status": "running"})
    s.add_event("t1", 1, "browserA", c["id"], {"event": "request", "trace": "t1"})
    assert s.conversation("browserB", c["id"]) is None and s.conversations("browserB") == []
    assert s.events("browserB", "t1") is None and s.events("browserA", "t1")[0]["event"] == "request"
    assert not s.rename("browserB", c["id"], "x") and not s.delete("browserB", c["id"])
    assert s.mark_interrupted() == 1                       # a running answer when the server restarts
    assert s.messages(c["id"])[-1]["meta"]["status"] == "interrupted"
    s.delete_from(c["id"], a)                              # regenerate: the answer and its events go
    assert [m["id"] for m in s.messages(c["id"])] == [u] and s.events("browserA", "t1") is None   # gone, not just empty
    assert s.delete("browserA", c["id"]) and s.conversations("browserA") == []


# ---------------------------------------------------------------- scanner: names after family words

def test_family_word_name_is_caught_without_clef(policy):
    """Found in the chat dashboard: with clef off, this name reached the cloud as written."""
    from focal.understand import PIIScanner
    s = PIIScanner([])
    named = lambda t: any(sp[2] == "PERSON" for sp in s.scan(t).spans)  # noqa: E731
    assert named("my best friend, Ana Lopez, wants to know about fractions")
    assert not named("My friend Isaac buys 3 apples. How many are left?")      # word problem: one name
    assert not named("My brother likes Albert Einstein's ideas")               # no name straight after the cue
    f, clients = chat(policy)                                                   # rules only, cloud preferred
    r, ev = ask(f, "My little brother Rahul Verma is 9 and keeps asking me how volcanoes erupt. How can I explain it simply?")
    assert [d for k, d in ev if k == "understand"][-1]["data_class"] != "PUBLIC"
    for payload in cloud_payloads(ev, clients):
        assert "Rahul" not in payload and "Verma" not in payload
    assert not clients[O.T3].calls
