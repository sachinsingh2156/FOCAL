"""Server-side storage for the dashboard chat: conversations, their messages, and every
pipeline event of every message, in one SQLite file (runs/dashboard/chats.db).

Everything is keyed by an anonymous browser id (a cookie), and every read checks it, so a visitor
only ever sees their own conversations and pipelines. Token-by-token stream events are not stored
one by one; the server stores each model attempt's full text as one "stream" event instead.

Safeguarding alerts are the exception: the staff page lists them for every browser. An
alert keeps its own copy of the message, so it stays when the conversation is deleted.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
  id TEXT PRIMARY KEY, client TEXT NOT NULL, title TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
  labels TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS conv_client ON conversations(client, updated);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, conv TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL,
  trace TEXT, meta TEXT NOT NULL DEFAULT '{}', created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS msg_conv ON messages(conv, id);
CREATE TABLE IF NOT EXISTS events (
  trace TEXT NOT NULL, seq INTEGER NOT NULL, client TEXT NOT NULL, conv TEXT NOT NULL, data TEXT NOT NULL,
  PRIMARY KEY (trace, seq));
CREATE TABLE IF NOT EXISTS alerts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, conv TEXT NOT NULL, trace TEXT, created REAL NOT NULL, text TEXT NOT NULL,
  student_id TEXT, status TEXT NOT NULL DEFAULT 'open', handled REAL, reply TEXT, note TEXT, delivered INTEGER);
CREATE INDEX IF NOT EXISTS alert_status ON alerts(status, id);
"""


def title_from(text: str) -> str:
    t = " ".join(text.split())
    return (t[:57] + "…") if len(t) > 58 else (t or "New chat")


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.lock = threading.Lock()

    # ------------------------------------------------------------ conversations
    def new_conversation(self, client: str, title: str = "New chat") -> dict[str, Any]:
        cid, now = uuid.uuid4().hex[:16], time.time()
        with self.lock, self.db:
            self.db.execute("INSERT INTO conversations (id, client, title, created, updated) VALUES (?,?,?,?,?)",
                            (cid, client, title, now, now))
        return {"id": cid, "title": title, "created": now, "updated": now, "labels": {}}

    def conversations(self, client: str) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.db.execute("SELECT id, title, created, updated, labels FROM conversations WHERE client=? "
                                   "ORDER BY updated DESC LIMIT 500", (client,)).fetchall()
        return [{**dict(r), "labels": json.loads(r["labels"])} for r in rows]

    def conversation(self, client: str, cid: str) -> dict[str, Any] | None:
        with self.lock:
            r = self.db.execute("SELECT id, title, created, updated, labels FROM conversations WHERE id=? AND client=?",
                                (cid, client)).fetchone()
        return {**dict(r), "labels": json.loads(r["labels"])} if r else None

    def rename(self, client: str, cid: str, title: str) -> bool:
        with self.lock, self.db:
            return self.db.execute("UPDATE conversations SET title=? WHERE id=? AND client=?",
                                   (title[:120], cid, client)).rowcount > 0

    def touch(self, cid: str, labels: dict[str, Any] | None = None, title: str | None = None) -> None:
        sets, args = ["updated=?"], [time.time()]
        if labels is not None:
            sets.append("labels=?"); args.append(json.dumps(labels))
        if title is not None:
            sets.append("title=?"); args.append(title)
        with self.lock, self.db:
            self.db.execute(f"UPDATE conversations SET {', '.join(sets)} WHERE id=?", (*args, cid))

    def delete(self, client: str, cid: str) -> bool:
        with self.lock, self.db:
            n = self.db.execute("DELETE FROM conversations WHERE id=? AND client=?", (cid, client)).rowcount
            if n:
                self.db.execute("DELETE FROM messages WHERE conv=?", (cid,))
                self.db.execute("DELETE FROM events WHERE conv=?", (cid,))
        return n > 0

    # ------------------------------------------------------------ messages
    def messages(self, cid: str) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.db.execute("SELECT id, role, content, trace, meta, created FROM messages WHERE conv=? ORDER BY id",
                                   (cid,)).fetchall()
        return [{**dict(r), "meta": json.loads(r["meta"])} for r in rows]

    def add_message(self, cid: str, role: str, content: str, trace: str | None = None,
                    meta: dict[str, Any] | None = None) -> int:
        with self.lock, self.db:
            cur = self.db.execute("INSERT INTO messages (conv, role, content, trace, meta, created) VALUES (?,?,?,?,?,?)",
                                  (cid, role, content, trace, json.dumps(meta or {}), time.time()))
            return int(cur.lastrowid)

    def update_message(self, mid: int, content: str, meta: dict[str, Any]) -> None:
        with self.lock, self.db:
            self.db.execute("UPDATE messages SET content=?, meta=? WHERE id=?", (content, json.dumps(meta), mid))

    def delete_from(self, cid: str, mid: int) -> list[str]:
        """Delete message `mid` and everything after it in the conversation (edit / regenerate).
        Returns the traces of the deleted messages, whose events are deleted too. Staff replies stay."""
        with self.lock, self.db:
            traces = [r[0] for r in self.db.execute("SELECT DISTINCT trace FROM messages WHERE conv=? AND id>=? "
                                                     "AND trace IS NOT NULL", (cid, mid))]
            self.db.execute("DELETE FROM messages WHERE conv=? AND id>=? AND role!='staff'", (cid, mid))
            for t in traces:
                self.db.execute("DELETE FROM events WHERE trace=?", (t,))
        return traces

    def mark_interrupted(self) -> int:
        """Answers still marked running when the server starts were cut off by a restart."""
        with self.lock, self.db:
            rows = self.db.execute("SELECT id, meta FROM messages WHERE role='assistant' AND meta LIKE '%running%'").fetchall()
            n = 0
            for r in rows:
                meta = json.loads(r["meta"])
                if meta.get("status") == "running":
                    meta["status"] = "interrupted"
                    self.db.execute("UPDATE messages SET meta=? WHERE id=?", (json.dumps(meta), r["id"]))
                    n += 1
        return n

    # ------------------------------------------------------------ safeguarding alerts
    def add_alert(self, cid: str, trace: str | None, text: str, student_id: str | None = None) -> int:
        """Store an alert and return its number. Sending the same message again in the same
        conversation while its alert is still open does not create a second one."""
        with self.lock, self.db:
            r = self.db.execute("SELECT id FROM alerts WHERE conv=? AND text=? AND status='open'", (cid, text)).fetchone()
            if r:
                return int(r["id"])
            return int(self.db.execute("INSERT INTO alerts (conv, trace, created, text, student_id) VALUES (?,?,?,?,?)",
                                       (cid, trace, time.time(), text, student_id)).lastrowid)

    def alerts(self, status: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM alerts" + (" WHERE status=?" if status else "") + " ORDER BY id DESC LIMIT 500",
                                   (status,) if status else ()).fetchall()
        return [dict(r) for r in rows]

    def handle_alert(self, aid: int, reply: str, note: str) -> dict[str, Any] | None:
        """Close an open alert. A reply is added to the student's conversation, if it still exists.
        None: there is no open alert with this number."""
        now = time.time()
        with self.lock, self.db:
            a = self.db.execute("SELECT * FROM alerts WHERE id=? AND status='open'", (aid,)).fetchone()
            if a is None:
                return None
            conv = self.db.execute("SELECT client FROM conversations WHERE id=?", (a["conv"],)).fetchone()
            delivered = bool(reply and conv)
            if delivered:
                self.db.execute("INSERT INTO messages (conv, role, content, meta, created) VALUES (?,'staff',?,'{}',?)",
                                (a["conv"], reply, now))
                self.db.execute("UPDATE conversations SET updated=? WHERE id=?", (now, a["conv"]))
            self.db.execute("UPDATE alerts SET status='handled', handled=?, reply=?, note=?, delivered=? WHERE id=?",
                            (now, reply or None, note or None, int(delivered) if reply else None, aid))
        return {"id": aid, "conv": a["conv"], "client": conv["client"] if conv else None, "delivered": delivered}

    # ------------------------------------------------------------ pipeline events
    def add_event(self, trace: str, seq: int, client: str, cid: str, ev: dict[str, Any]) -> None:
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO events (trace, seq, client, conv, data) VALUES (?,?,?,?,?)",
                            (trace, seq, client, cid, json.dumps(ev, default=str)))

    def events(self, client: str, trace: str) -> list[dict[str, Any]] | None:
        with self.lock:
            rows = self.db.execute("SELECT data, client FROM events WHERE trace=? ORDER BY seq", (trace,)).fetchall()
            if not rows:
                owner = self.db.execute("SELECT c.client FROM messages m JOIN conversations c ON c.id=m.conv "
                                        "WHERE m.trace=? LIMIT 1", (trace,)).fetchone()
                return [] if owner and owner[0] == client else None
        if rows[0]["client"] != client:
            return None
        return [json.loads(r["data"]) for r in rows]
