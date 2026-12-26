"""The chat app's staff page: alerts are stored, protected by a password, and answered in the chat."""
import http.client
import json
import threading

import pytest

from focal.dashboard import server
from focal.dashboard.store import Store
from focal.types import Request


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "STORE", Store(tmp_path / "chats.db"))
    monkeypatch.setattr(server, "STAFF_PASSWORD", "right")
    monkeypatch.setattr(server, "BUS", server.Bus())
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    srv = server.Server(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def call(method, path, body=None, pw="right"):
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        c.request(method, path, json.dumps(body) if body is not None else None, {"Authorization": f"Bearer {pw}"} if pw else {})
        r = c.getresponse()
        out = r.status, json.loads(r.read())
        c.close()
        return out
    yield call
    srv.shutdown()
    srv.server_close()


def distress(client="a" * 32, trace="t1", text="I feel hopeless"):
    conv = server.STORE.new_conversation(client)["id"]
    server.STORE.add_message(conv, "user", text, trace)
    server.BUS.register(trace, client, conv)
    return conv, server.store_alert(Request(text=text, trace=trace))


def test_alert_is_listed_and_the_reply_reaches_the_chat(app):
    conv, stored = distress()
    assert stored
    live = server.BUS.subscribe("a" * 32)
    other = server.BUS.subscribe("b" * 32)
    code, j = app("GET", "/api/staff/alerts")
    assert code == 200 and [a["text"] for a in j["alerts"]] == ["I feel hopeless"]
    aid = j["alerts"][0]["id"]
    assert app("POST", f"/api/staff/alerts/{aid}", {"reply": "Come to room 4 now.", "note": "called parents"}) == (200, {"ok": True, "delivered": True})
    assert live.get_nowait() == {"event": "staff_reply", "conv": conv} and other.empty()
    last = server.STORE.messages(conv)[-1]
    assert (last["role"], last["content"]) == ("staff", "Come to room 4 now.")
    assert "called parents" not in str(server.STORE.messages(conv))      # the note stays with staff
    assert app("GET", "/api/staff/alerts")[1]["alerts"] == []
    assert app("GET", "/api/staff/alerts?all=1")[1]["alerts"][0]["status"] == "handled"
    assert app("POST", f"/api/staff/alerts/{aid}", {"reply": "again"})[0] == 409


def test_alerts_need_the_password(app, monkeypatch):
    distress()
    for pw in (None, "", "wrong"):
        assert app("GET", "/api/staff/alerts", pw=pw)[0] == 401
        assert app("POST", "/api/staff/alerts/1", {"reply": "x"}, pw="wrong")[0] == 401
    monkeypatch.setattr(server, "STAFF_PASSWORD", "")                    # not set up: closed, and nothing is promised
    assert app("GET", "/api/staff/alerts", pw="")[0] == 401
    assert distress(trace="t2")[1] is False


def test_repeats_and_deleted_chats(app):
    conv, _ = distress()
    req = Request(text="I feel hopeless", trace="t1")
    assert server.store_alert(req) and len(server.STORE.alerts()) == 1   # regenerate: no second alert
    server.STORE.delete("a" * 32, conv)
    a = server.STORE.alerts("open")[0]                                   # deleting the chat keeps the alert
    r = server.STORE.handle_alert(a["id"], "Please come and see me", "")
    assert r["delivered"] is False and server.STORE.alerts()[0]["delivered"] == 0
    assert server.store_alert(Request(text="x", trace="unknown")) is False


def test_staff_reply_survives_regenerate(app):
    conv, _ = distress()
    server.STORE.handle_alert(1, "I am here", "")
    server.STORE.delete_from(conv, server.STORE.messages(conv)[0]["id"])
    assert [m["role"] for m in server.STORE.messages(conv)] == ["staff"]


def test_password_is_created_once(tmp_path, monkeypatch):
    monkeypatch.delenv("FOCAL_STAFF_PASSWORD", raising=False)
    p = tmp_path / "staff_password.txt"
    pw = server.staff_password(p)
    assert len(pw) >= 20 and server.staff_password(p) == pw and p.stat().st_mode & 0o777 == 0o600
    monkeypatch.setenv("FOCAL_STAFF_PASSWORD", "from the school")
    assert server.staff_password(p) == "from the school"
