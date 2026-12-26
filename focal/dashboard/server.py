"""FOCAL dashboard: a chat assistant, and a live view of the pipeline behind every
message.

Standard library only (ThreadingHTTPServer + Server-Sent Events + SQLite):
  GET    /                         the app (static/index.html, app.js, app.css)
  GET    /api/health               models in Ollama, clef, cloud switch, limits
  GET    /api/roster               synthetic roster for the signed-in-student picker
  GET    /api/conversations        this browser's conversations, newest first
  GET    /api/conversations/<id>   one conversation with its messages
  PATCH  /api/conversations/<id>   {title}
  DELETE /api/conversations/<id>
  POST   /api/chat                 {conversation_id?, text, settings, regenerate?, edit_message_id?} -> {trace, ...}
  POST   /api/stop/<trace>         stop a running answer
  GET    /api/trace/<trace>        every pipeline event of one message (for the pipeline view)
  GET    /api/events               SSE: this browser's live pipeline events, tokens included
  POST   /api/render/<trace>       the browser's drawing of a visual answer: {ok, error, png}
  GET    /staff                    staff page: safeguarding alerts (needs the staff password)
  GET    /api/staff/alerts         open alerts; ?all=1 also lists the handled ones
  POST   /api/staff/alerts/<id>    {reply, note}: close an alert; the reply appears in the student's chat

Each browser gets an anonymous id in a cookie; conversations, pipelines and live events are only
ever shown to the browser that owns them. Everything is stored in runs/dashboard/chats.db.
The one exception: a message that shows distress is stored as an alert for the staff page, and the
reply tells the student so. The staff password is FOCAL_STAFF_PASSWORD, or is created on the first
start in runs/dashboard/staff_password.txt.

Privacy: cloud tiers are off unless the "allow cloud" setting is on; the policy and the egress
guard apply as everywhere else. Within a conversation the labels only become stricter (see
Focal._apply_context): personal data said earlier keeps later turns off the cloud or redacted.

Run: python -m focal.dashboard.server [--port 8765] [--host 0.0.0.0] [--local-cloud-only]
It listens on every network interface by default (phones and laptops on the same network, or a
Cloudflare tunnel pointed at http://localhost:8765). Any page may switch the cloud on, which spends
the OpenRouter credit; --local-cloud-only limits that to a browser on this machine (note: through a
tunnel every visitor arrives from 127.0.0.1).
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import queue
import re
import secrets
import socket
import sys
import threading
import time
import traceback
import uuid
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from focal.dashboard.store import Store, title_from  # noqa: E402
from focal.system import build  # noqa: E402
from focal.tiers import OLLAMA_URL  # noqa: E402
from focal.types import Conn, Device, Request, SystemState  # noqa: E402

STATIC = Path(__file__).with_name("static")
STATIC_FILES = {"/": ("index.html", "text/html; charset=utf-8"), "/index.html": ("index.html", "text/html; charset=utf-8"),
                "/app.js": ("app.js", "text/javascript; charset=utf-8"), "/visuals.js": ("visuals.js", "text/javascript; charset=utf-8"), "/app.css": ("app.css", "text/css; charset=utf-8"),
                "/staff": ("staff.html", "text/html; charset=utf-8"), "/staff.js": ("staff.js", "text/javascript; charset=utf-8")}
RUN_DIR = ROOT / "runs/dashboard"
STUDENTS = json.loads((ROOT / "data/workload/roster.json").read_text())
ANSWERS = json.loads((ROOT / "data/workload/answer_key.json").read_text()) \
    if (ROOT / "data/workload/answer_key.json").exists() else {}
MAX_TEXT = 60_000                     # characters in one message (about 15k tokens)
STORE: Store | None = None            # opened in main()
COOKIE = "focal_client"
STAFF_PASSWORD = ""                   # set in main(); empty: no staff page, and no alert is promised
CLASS_ORDER = ["PUBLIC", "INSTITUTIONAL", "PERSONAL", "SENSITIVE"]
STORED_STREAM_FLUSH = {"tier_end", "retract", "final", "error"}


class Bus:
    """Routes pipeline events to the browser that asked, and stores them. Token events go out live
    but are stored as one "stream" event per model attempt."""

    def __init__(self) -> None:
        self.subs: dict[queue.Queue, str] = {}
        self.owners: dict[str, tuple[str, str]] = {}            # trace -> (client, conversation)
        self.seq: dict[str, int] = {}
        self.streams: dict[str, dict[str, Any]] = {}            # trace -> current attempt's text
        self.lock = threading.Lock()

    def register(self, trace: str, client: str, conv: str) -> None:
        with self.lock:
            self.owners[trace] = (client, conv)
            self.seq[trace] = 0

    def owner(self, trace: str) -> tuple[str, str] | None:
        with self.lock:
            return self.owners.get(trace)

    def _store(self, trace: str, client: str, conv: str, ev: dict[str, Any]) -> None:
        self.seq[trace] = self.seq.get(trace, 0) + 1
        if STORE is not None:
            STORE.add_event(trace, self.seq[trace], client, conv, ev)

    def publish(self, kind: str, data: dict[str, Any]) -> None:
        trace = data.get("trace", "")
        with self.lock:
            own = self.owners.get(trace)
            if own is None:
                return
            client, conv = own
            ev = {"event": kind, **data, "conv": conv}
            if kind == "token":
                st = self.streams.setdefault(trace, {"tier": data.get("tier"), "text": [], "think": [], "t_ms": data.get("t_ms")})
                st["think" if data.get("kind") == "think" else "text"].append(data.get("delta", ""))
            else:
                if kind == "tier_start":
                    self.streams[trace] = {"tier": data.get("tier"), "text": [], "think": [], "t_ms": data.get("t_ms")}
                elif kind in STORED_STREAM_FLUSH and trace in self.streams:
                    st = self.streams.pop(trace)
                    if st["text"] or st["think"]:
                        self._store(trace, client, conv, {"event": "stream", "trace": trace, "tier": st["tier"],
                                                          "text": "".join(st["text"]), "think": "".join(st["think"]),
                                                          "t_ms": st["t_ms"], "conv": conv})
                self._store(trace, client, conv, ev)
            targets = [q for q, c in self.subs.items() if c == client]
        for q in targets:
            q.put(ev)

    def send(self, client: str, ev: dict[str, Any]) -> None:
        """An event that belongs to no running answer (a staff reply)."""
        with self.lock:
            targets = [q for q, c in self.subs.items() if c == client]
        for q in targets:
            q.put(ev)

    def partial(self, trace: str) -> dict[str, Any] | None:
        """The attempt being written right now, for a page that opens the pipeline mid-answer."""
        with self.lock:
            st = self.streams.get(trace)
            if not st:
                return None
            return {"event": "stream", "trace": trace, "tier": st["tier"], "text": "".join(st["text"]),
                    "think": "".join(st["think"]), "t_ms": st["t_ms"]}

    def finish(self, trace: str) -> None:
        with self.lock:
            self.streams.pop(trace, None)
            self.seq.pop(trace, None)

    def subscribe(self, client: str) -> queue.Queue:
        q: queue.Queue = queue.Queue()
        with self.lock:
            self.subs[q] = client
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            self.subs.pop(q, None)

    def has(self, client: str) -> bool:
        with self.lock:
            return client in self.subs.values()


BUS = Bus()


class Renders:
    """Visual answers are drawn by the asking browser (Chart.js, Mermaid, SVG, three.js). The
    pipeline waits for the picture, then clef checks it."""

    def __init__(self) -> None:
        self.waiting: dict[str, tuple[threading.Event, dict]] = {}
        self.lock = threading.Lock()

    def wait(self, trace: str, renderer: str, code: str, timeout: float = 25.0) -> dict | None:
        own = BUS.owner(trace)
        if own is None or not BUS.has(own[0]):          # the page that asked is closed: nobody can draw it
            return None
        ev, box = threading.Event(), {}
        with self.lock:
            self.waiting[trace] = (ev, box)
        ok = ev.wait(timeout)
        with self.lock:
            self.waiting.pop(trace, None)
        return box if ok else None

    def deliver(self, trace: str, result: dict) -> bool:
        with self.lock:
            item = self.waiting.get(trace)
        if not item:
            return False
        item[1].update(result)
        item[0].set()
        return True


RENDERS = Renders()


def store_alert(req: Request) -> bool:
    """Called by the engine before it answers a message that shows distress. True only once the alert
    is stored where the staff page reads it."""
    own = BUS.owner(req.trace)
    if STORE is None or not STAFF_PASSWORD or own is None:
        return False
    return STORE.add_alert(own[1], req.trace, req.text, req.student_id) > 0


def staff_password(path: Path) -> str:
    """FOCAL_STAFF_PASSWORD, or one created on the first start and kept in a file only the owner can read."""
    given = os.environ.get("FOCAL_STAFF_PASSWORD", "").strip()
    if given:
        return given
    if path.exists():
        return path.read_text().strip()
    pw = secrets.token_urlsafe(18)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(pw + "\n")
    return pw


class Systems:
    """One FOCAL instance per settings combination, built on first use; one request at a time,
    because the local models share one GPU."""

    def __init__(self) -> None:
        self.cache: dict[tuple, Any] = {}
        self.lock = threading.Lock()
        self.run_lock = threading.Lock()
        self.waiting: list[str] = []

    def get(self, allow_cloud: bool, clef: str | None, device: str, clef_verify: bool = False,
            prefer_cloud: bool = False):
        prefer_cloud = prefer_cloud and allow_cloud
        key = (allow_cloud, clef, device, clef_verify and bool(clef), prefer_cloud)
        with self.lock:
            if key not in self.cache:
                self.cache[key] = build(STUDENTS, ANSWERS, device_profile=device if device != "NONE" else "MID",
                                        allow_spend=allow_cloud, run_dir=RUN_DIR, clef=clef, visual=True,
                                        clef_verify=clef_verify and bool(clef), cloud_model=CLOUD["model"],
                                        cloud_provider=CLOUD["provider"], prefer_cloud=prefer_cloud, chat=True)
                self.cache[key].staff_inbox = False      # staff see safeguarding alerts only: promise nothing else
                self.cache[key].staff_alert = store_alert
            return self.cache[key]

    def announce_queue(self) -> None:
        with self.lock:
            waiting = list(self.waiting)
        for i, tr in enumerate(waiting):
            BUS.publish("queued", {"trace": tr, "t_ms": 0, "position": i + 1})


SYSTEMS = Systems()
CANCELS: dict[str, threading.Event] = {}


def state_of(sc: dict[str, Any]) -> SystemState:
    dev = sc.get("device", "MID")
    device = Device(profile=dev, local_models=() if dev == "NONE" else
                    (("qwen2.5:1.5b",) if dev == "LOW" else ("qwen2.5:3b",)))
    return SystemState(conn=Conn(sc.get("conn", "GOOD")), lan_up=bool(sc.get("lan_up", True)), device=device,
                       edge_queue=int(sc.get("edge_queue", 0) or 0))


ALLOW_REMOTE_CLOUD = True       # --local-cloud-only sets False
# Cloud tier for the dashboard. Default: gemini-3.8-flash through OpenRouter. Change with --cloud-model.
CLOUD = {"model": "google/gemini-3.8-flash", "provider": "openrouter"}
LOCAL_ADDRS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}


def lan_ips() -> list[str]:
    """This machine's addresses on the local network (no packets are sent)."""
    ips: set[str] = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))          # UDP connect only picks a route
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith("127."))


def merged_labels(prior: dict[str, Any], rec: dict[str, Any]) -> dict[str, Any]:
    """A conversation's labels after one more turn: the most restrictive of the two."""
    dc = max(prior.get("data_class", "PUBLIC"), rec.get("data_class", "PUBLIC"), key=CLASS_ORDER.index)
    task = rec.get("task") if rec.get("task") not in (None, "unknown") else prior.get("task")
    return {"data_class": dc, "identity_coupled": bool(prior.get("identity_coupled") or rec.get("identity_coupled")),
            "safeguarding": bool(prior.get("safeguarding") or rec.get("safeguarding")), "task": task}


def run_chat(trace: str, client: str, cid: str, req: Request, sc: dict[str, Any], amid: int) -> None:
    cancel = CANCELS[trace]
    clef = (sc.get("clef_model") or "clef-flash") if sc.get("clef", True) else None
    with SYSTEMS.lock:
        SYSTEMS.waiting.append(trace)
    if SYSTEMS.run_lock.locked():
        SYSTEMS.announce_queue()
    try:
        with SYSTEMS.run_lock:
            with SYSTEMS.lock:
                SYSTEMS.waiting.remove(trace)
            SYSTEMS.announce_queue()
            if cancel.is_set():
                STORE.update_message(amid, "", {"status": "stopped", "final": "REFUSE", "flags": ["stopped"]})
                BUS.publish("final", {"trace": trace, "t_ms": 0, "answer": "", "final": "REFUSE", "flags": ["stopped"],
                                      "cost": {}, "wall_ms": 0, "energy_j": 0, "steps": []})
                return
            focal = SYSTEMS.get(bool(sc.get("allow_cloud", False)), clef, sc.get("device", "MID"),
                                bool(sc.get("clef_verify", False)), bool(sc.get("prefer_cloud", False)))
            r = focal.handle(req, state_of(sc), emit=BUS.publish, cancel=cancel.is_set,
                             render=lambda tr, renderer, code: RENDERS.wait(tr, renderer, code))
            rec = r.record
            model = next((s.get("model") for s in reversed(rec.get("steps", [])) if s.get("model")), None)
            STORE.update_message(amid, r.answer, {"status": "stopped" if "stopped" in r.flags else "done",
                                                  "final": r.final, "flags": r.flags, "model": model,
                                                  "wall_ms": rec.get("wall_ms"), "cost": rec.get("cost")})
            conv = STORE.conversation(client, cid) or {}
            STORE.touch(cid, labels=merged_labels(conv.get("labels") or {}, rec))
    except Exception as e:  # noqa: BLE001
        with SYSTEMS.lock:
            if trace in SYSTEMS.waiting:
                SYSTEMS.waiting.remove(trace)
        STORE.update_message(amid, "", {"status": "error", "error": f"{type(e).__name__}: {e}"})
        BUS.publish("error", {"trace": trace, "error": f"{type(e).__name__}: {e}",
                              "where": traceback.format_exc(limit=3)[-600:]})
    finally:
        CANCELS.pop(trace, None)
        BUS.finish(trace)


def health() -> dict[str, Any]:
    try:
        tags = httpx.get(f"{OLLAMA_URL}/api/tags", timeout=3).json().get("models", [])
        names = sorted(m["name"] for m in tags)
    except Exception as e:  # noqa: BLE001
        return {"ollama": False, "error": str(e)[:100], "models": []}
    return {"ollama": True, "models": names, "clef": [n for n in names if n.startswith("clef")]}


class Server(ThreadingHTTPServer):
    """Phones and browsers drop connections all the time (a closed tab, a preconnect that is never
    used, a page reload during the live stream). That is normal, so it is not printed as an error."""
    daemon_threads = True
    DROPPED = (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError)

    def handle_error(self, request: Any, client_address: Any) -> None:
        if isinstance(sys.exc_info()[1], self.DROPPED):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    server_version = "FOCAL/2.0"
    _new_cookie: str | None = None

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet
        pass

    # ------------------------------------------------------------ helpers
    def _client(self) -> str:
        c = SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except Exception:  # noqa: BLE001
            pass
        v = c.get(COOKIE)
        if v and re.fullmatch(r"[a-f0-9]{32}", v.value):
            return v.value
        if not self._new_cookie:
            self._new_cookie = uuid.uuid4().hex
        return self._new_cookie

    def _common_headers(self) -> None:
        if self._new_cookie:
            self.send_header("Set-Cookie", f"{COOKIE}={self._new_cookie}; Path=/; Max-Age=31536000; SameSite=Lax; HttpOnly")
        self.send_header("Cache-Control", "no-cache")

    def _local(self) -> bool:
        """This machine, whichever address the page was opened on: a browser on this computer that
        opens http://<own LAN IP>:8765 connects from that same IP."""
        ip = self.client_address[0]
        try:
            own = self.connection.getsockname()[0]
        except OSError:
            own = None
        return ip in LOCAL_ADDRS or ip == own

    def _cloud_ok(self) -> bool:
        return self._local() or ALLOW_REMOTE_CLOUD

    def _json(self, obj: Any, code: int = 200) -> None:
        b = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self._common_headers()
        self.end_headers()
        self.wfile.write(b)

    def _body(self) -> dict[str, Any]:
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n > 8_000_000:
            return {}
        try:
            d = json.loads(self.rfile.read(n) or b"{}")
            return d if isinstance(d, dict) else {}
        except json.JSONDecodeError:
            return {}

    def _path(self) -> str:
        return self.path.split("?", 1)[0]

    def _staff(self) -> bool:
        """The staff password, sent with every staff request. A wrong one costs a second, so guessing is slow."""
        h = self.headers.get("Authorization", "")
        given = h[7:].strip() if h.startswith("Bearer ") else ""
        if STAFF_PASSWORD and hmac.compare_digest(given.encode(), STAFF_PASSWORD.encode()):
            return True
        time.sleep(1.0)
        self._json({"error": "wrong staff password"}, 401)
        return False

    # ------------------------------------------------------------ GET
    def do_GET(self) -> None:  # noqa: N802
        client = self._client()
        path = self._path()
        if path in STATIC_FILES:
            name, ctype = STATIC_FILES[path]
            b = (STATIC / name).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self._common_headers()
            self.end_headers()
            self.wfile.write(b)
        elif path == "/api/health":
            self._json({**health(), "cloud_ok": self._cloud_ok(), "local": self._local(),
                        "cloud_model": CLOUD["model"], "max_text": MAX_TEXT})
        elif path == "/api/roster":          # synthetic roster: ids and names for the sign-in picker
            self._json([{"id": st["id"], "name": st["name"]} for st in STUDENTS])
        elif path == "/api/conversations":
            self._json({"conversations": STORE.conversations(client)})
        elif path.startswith("/api/conversations/"):
            cid = path.rsplit("/", 1)[-1]
            conv = STORE.conversation(client, cid)
            if not conv:
                return self._json({"error": "not found"}, 404)
            self._json({"conversation": conv, "messages": STORE.messages(cid)})
        elif path.startswith("/api/trace/"):
            trace = path.rsplit("/", 1)[-1]
            evs = STORE.events(client, trace)
            if evs is None:
                return self._json({"error": "not found"}, 404)
            part = BUS.partial(trace)
            self._json({"trace": trace, "events": evs + ([part] if part else []), "running": trace in CANCELS})
        elif path == "/api/staff/alerts":
            if self._staff():
                self._json({"alerts": STORE.alerts(None if self.path.endswith("?all=1") else "open"),
                            "names": {st["id"]: st["name"] for st in STUDENTS}})
        elif path == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self._common_headers()
            self.end_headers()
            q = BUS.subscribe(client)
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    try:
                        ev = q.get(timeout=15)
                        self.wfile.write(f"data: {json.dumps(ev, default=str)}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                BUS.unsubscribe(q)
        else:
            self._json({"error": "not found"}, 404)

    # ------------------------------------------------------------ POST
    def do_POST(self) -> None:  # noqa: N802
        client = self._client()
        path = self._path()
        if path == "/api/chat":
            return self._chat(client, self._body())
        if path == "/api/conversations":
            return self._json({"conversation": STORE.new_conversation(client)})
        if path.startswith("/api/stop/"):
            trace = path.rsplit("/", 1)[-1]
            own = BUS.owner(trace)
            if not own or own[0] != client or trace not in CANCELS:
                return self._json({"stopped": False})
            CANCELS[trace].set()
            return self._json({"stopped": True})
        if path.startswith("/api/render/"):
            trace = path.rsplit("/", 1)[-1]
            own = BUS.owner(trace)
            b = self._body()
            ok = bool(own and own[0] == client) and RENDERS.deliver(
                trace, {"ok": bool(b.get("ok")), "error": b.get("error"), "png": b.get("png")})
            return self._json({"accepted": ok})
        if re.fullmatch(r"/api/staff/alerts/\d{1,12}", path):
            b = self._body()
            if not self._staff():
                return None
            r = STORE.handle_alert(int(path.rsplit("/", 1)[-1]), str(b.get("reply") or "").strip()[:4000],
                                   str(b.get("note") or "").strip()[:4000])
            if r is None:
                return self._json({"error": "this alert is already handled"}, 409)
            if r["delivered"]:
                BUS.send(r["client"], {"event": "staff_reply", "conv": r["conv"]})
            return self._json({"ok": True, "delivered": r["delivered"]})
        self._json({"error": "not found"}, 404)

    def _chat(self, client: str, b: dict[str, Any]) -> None:
        text = str(b.get("text") or "")
        if len(text) > MAX_TEXT:
            return self._json({"error": f"message too long ({len(text):,} characters; the limit is {MAX_TEXT:,})"}, 413)
        cid = b.get("conversation_id")
        conv = STORE.conversation(client, cid) if cid else None
        if cid and not conv:
            return self._json({"error": "conversation not found"}, 404)
        if conv is None:
            if not text.strip():
                return self._json({"error": "empty message"}, 400)
            conv = STORE.new_conversation(client, title_from(text))
        cid = conv["id"]
        msgs = STORE.messages(cid)
        if any(m["role"] == "assistant" and m["meta"].get("status") == "running" for m in msgs):
            return self._json({"error": "still answering the previous message"}, 409)
        if b.get("regenerate"):
            last_user = next((m for m in reversed(msgs) if m["role"] == "user"), None)
            if not last_user:
                return self._json({"error": "nothing to regenerate"}, 400)
            text = last_user["content"]
            STORE.delete_from(cid, last_user["id"])
        elif b.get("edit_message_id") is not None:
            target = next((m for m in msgs if m["id"] == b["edit_message_id"] and m["role"] == "user"), None)
            if not target:
                return self._json({"error": "message not found"}, 404)
            STORE.delete_from(cid, target["id"])
        if not text.strip():
            return self._json({"error": "empty message"}, 400)
        msgs = STORE.messages(cid)
        history = [{"role": m["role"], "content": m["content"]} for m in msgs
                   if m["role"] != "staff" and m["content"].strip() and m["meta"].get("status") not in ("error", "running")]
        if not msgs:
            STORE.touch(cid, title=title_from(text))
        sc = b.get("settings") or {}
        if not self._cloud_ok():
            sc["allow_cloud"] = False          # another device may not spend the API credit (--local-cloud-only)
        trace = uuid.uuid4().hex[:12]
        req = Request(text=text, role=sc.get("role", "student") if sc.get("role") in ("student", "teacher", "admin") else "student",
                      mode="exam" if sc.get("exam") else "normal", student_id=sc.get("student_id") or None,
                      trace=trace, history=history, context_labels=conv.get("labels") or None)
        umid = STORE.add_message(cid, "user", text, trace)
        amid = STORE.add_message(cid, "assistant", "", trace, {"status": "running"})
        STORE.touch(cid)
        BUS.register(trace, client, cid)
        CANCELS[trace] = threading.Event()
        threading.Thread(target=run_chat, args=(trace, client, cid, req, sc, amid), daemon=True).start()
        self._json({"trace": trace, "conversation": STORE.conversation(client, cid),
                    "user_message_id": umid, "assistant_message_id": amid})

    # ------------------------------------------------------------ PATCH / DELETE
    def do_PATCH(self) -> None:  # noqa: N802
        client = self._client()
        path = self._path()
        if path.startswith("/api/conversations/"):
            title = str(self._body().get("title") or "").strip()
            ok = bool(title) and STORE.rename(client, path.rsplit("/", 1)[-1], title)
            return self._json({"ok": ok}, 200 if ok else 400)
        self._json({"error": "not found"}, 404)

    def do_DELETE(self) -> None:  # noqa: N802
        client = self._client()
        path = self._path()
        if path.startswith("/api/conversations/"):
            return self._json({"ok": STORE.delete(client, path.rsplit("/", 1)[-1])})
        self._json({"error": "not found"}, 404)


def main() -> None:
    global ALLOW_REMOTE_CLOUD, STORE, STAFF_PASSWORD
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="0.0.0.0",
                    help="0.0.0.0 = reachable on the network (default); 127.0.0.1 = this machine only")
    ap.add_argument("--local-cloud-only", action="store_true",
                    help="only a browser on this machine may switch the cloud tiers on")
    ap.add_argument("--allow-remote-cloud", action="store_true",
                    help="the default now; kept so older commands still run")
    ap.add_argument("--cloud-model", default=CLOUD["model"], help="a model listed under cloud: in configs/costs.yaml")
    ap.add_argument("--cloud-provider", default=None, choices=["openrouter", "gemini"],
                    help="default: openrouter for names with a '/', else the Gemini API")
    ap.add_argument("--db", default=str(RUN_DIR / "chats.db"), help="where conversations are stored")
    a = ap.parse_args()
    CLOUD["model"] = a.cloud_model
    CLOUD["provider"] = a.cloud_provider or ("openrouter" if "/" in a.cloud_model else "gemini")
    ALLOW_REMOTE_CLOUD = not a.local_cloud_only
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    STORE = Store(Path(a.db))
    STAFF_PASSWORD = staff_password(RUN_DIR / "staff_password.txt")
    n = STORE.mark_interrupted()
    srv = Server((a.host, a.port), Handler)
    print(f"FOCAL dashboard on http://localhost:{a.port}", flush=True)
    if a.host in ("0.0.0.0", "", "::"):
        for ip in lan_ips():
            print(f"  on your network:  http://{ip}:{a.port}", flush=True)
    print(f"  cloud tier: {CLOUD['model']} via {CLOUD['provider']}", flush=True)
    print("  cloud switch: " + ("allowed from any device" if ALLOW_REMOTE_CLOUD else "this machine only"), flush=True)
    print(f"  staff alerts: http://localhost:{a.port}/staff (password: "
          + ("FOCAL_STAFF_PASSWORD" if os.environ.get("FOCAL_STAFF_PASSWORD", "").strip() else str(RUN_DIR / "staff_password.txt"))
          + ")", flush=True)
    print(f"  chats: {a.db}" + (f" ({n} unfinished answers from the last run marked as interrupted)" if n else ""), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nFOCAL dashboard stopped.", flush=True)
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
