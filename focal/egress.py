"""Egress guard: the only path to the cloud.

1. policy re-check on every attempt (retries and failover included)
2. T3R: redaction with typed placeholders and generalisation; local restoration map
3. deterministic hard scrub of the outgoing payload; block if any identifier remains
4. send, receive, restore
5. egress log: payload hash, categories redacted, destination. Never raw text.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .policy import check_egress
from .types import Labels, Option, Request, TierResult
from .understand import _PII_PATTERNS, PIIScanner, roster_regex

_AGE = re.compile(r"\b(\d{1,2})[-\s]?(?:years?|yrs?)[-\s]?old\b", re.I)


def _age_band(m: re.Match) -> str:
    a = int(m.group(1))
    band = "a child" if a < 11 else "a young teenager" if a < 14 else "a teenager" if a < 18 else "an adult"
    return band


@dataclass
class Redaction:
    text: str
    mapping: dict[str, str]          # placeholder -> original
    categories: list[str]


# Generalisation of school-tool records (RQ4, 8 Dec 2026). Exact marks and attendance identify a
# student by record linkage even with the name removed (DR-SL). Levels, coarsest last:
#   exact    — unchanged
#   band3    — each mark as below 50 / 50 to 74 / 75 or above; attendance in three bands
#   rank     — subjects ordered weakest to strongest, no values; attendance dropped
#   weakest2 — only the two weakest subjects; attendance dropped
#   weakest2_list — weakest2, plus the student's other subjects in alphabetical order with no
#              marks (8 Dec 2026: weakest2 alone made models plan for two subjects only). Every
#              student in a class takes the same subjects, so the list adds no linkage signal.
RECORD_LEVELS = ("exact", "band3", "rank", "weakest2", "weakest2_list")
DEFAULT_RECORDS = "weakest2_list"
_MARKS = re.compile(r"^Marks: (.+)$", re.M)
_ATTEND = re.compile(r"^Attendance: (\d+)/(\d+) days \([\d.]+%\)\.\n?", re.M)


def mark_band(m: float) -> str:
    return "below 50" if m < 50 else "50 to 74" if m < 75 else "75 or above"


def attend_band(pct: float) -> str:
    return "90% or more" if pct >= 90 else "75 to 89%" if pct >= 75 else "below 75%"


def subject_order(marks: dict[str, float]) -> list[str]:
    return [s for s, _ in sorted(marks.items(), key=lambda kv: (kv[1], kv[0]))]


def generalise_records(text: str, level: str = DEFAULT_RECORDS) -> str:
    if level == "exact":
        return text
    assert level in RECORD_LEVELS, level

    def marks_line(m: re.Match) -> str:
        marks = {}
        for part in m.group(1).split(","):
            bits = part.strip().rsplit(" ", 1)
            if len(bits) == 2 and bits[1].replace(".", "", 1).isdigit():
                marks[bits[0]] = float(bits[1])
        if not marks:
            return m.group(0)
        if level == "band3":
            return "Marks (banded): " + ", ".join(f"{s} {mark_band(v)}" for s, v in marks.items())
        order = subject_order(marks)
        if level == "rank":
            return "Subjects from weakest to strongest: " + ", ".join(order)
        line = "Weakest subjects: " + ", ".join(order[:2])
        if level == "weakest2_list" and order[2:]:
            line += "\nOther subjects (no marks given): " + ", ".join(sorted(order[2:]))
        return line

    def attend_line(m: re.Match) -> str:
        if level != "band3":
            return ""
        return f"Attendance: {attend_band(100 * int(m.group(1)) / int(m.group(2)))}.\n"

    return _ATTEND.sub(attend_line, _MARKS.sub(marks_line, text))


# Split plan (evening of 8 Dec 2026; EgressGuard uses it for T3R study plans that carry marks): the cloud
# writes the plan from the weakest2_list payload but leaves one hours placeholder per subject;
# after restore() the local side fills the hours from the exact marks and puts a line with the
# marks on top (marks_note). No mark leaves the device. Measured in scripts/records_quality.py.
SPLIT_HOURS_PER_WEEK = 10.0
_HOURS = re.compile(r"\[HOURS_([A-Z]+)\]")


def split_instruction(subjects: list[str]) -> str:
    eg = subjects[0].upper() if subjects else "MATHS"
    return ("\n\nFormat: write one section per subject (" + ", ".join(subjects) + "). Start each section with "
            f"the line \"Time this week: [HOURS_<SUBJECT>] hours\", with the subject in capitals, e.g. [HOURS_{eg}]. "
            "Copy these placeholders exactly and do not choose the hours or totals yourself: the school's system "
            "fills them in from the student's full marks. In each section give three or four short, concrete "
            "activities for the week; keep the whole plan brief and do not mention the placeholders.")


def generalised_subjects(payload: str) -> list[str]:
    """Subjects named in a weakest2 / weakest2_list payload, in payload order."""
    out: list[str] = []
    for line in payload.splitlines():
        for head in ("Weakest subjects: ", "Other subjects (no marks given): "):
            if line.startswith(head):
                out += [x.strip() for x in line[len(head):].split(",") if x.strip()]
    return out


def marks_of(text: str) -> dict[str, float]:
    m = _MARKS.search(text)
    out: dict[str, float] = {}
    for part in (m.group(1).split(",") if m else []):
        bits = part.strip().rsplit(" ", 1)
        if len(bits) == 2 and bits[1].replace(".", "", 1).isdigit():
            out[bits[0].lower()] = float(bits[1])
    return out


def split_hours(marks: dict[str, float], total: float = SPLIT_HOURS_PER_WEEK) -> dict[str, float]:
    """Hours per subject in proportion to (100 − mark), at least 10 points of need each, in quarter
    hours (at least half an hour); the weakest subject is kept strictly ahead after rounding."""
    need = {s: max(100.0 - v, 10.0) for s, v in marks.items()}
    z = sum(need.values()) or 1.0
    h = {s: max(0.5, round(4 * total * n / z) / 4) for s, n in need.items()}
    if h:
        w = min(marks, key=lambda s: (marks[s], s))
        if any(h[s] >= h[w] for s in h if s != w and marks[s] > marks[w]):
            h[w] = max(h[s] for s in h if s != w) + 0.25
    return h


def fill_hours(answer: str, original_user: str) -> tuple[str, int]:
    """Replace [HOURS_X] placeholders with hours from the exact marks; returns (text, placeholders filled)."""
    hours = split_hours(marks_of(original_user))
    n = 0

    def sub(m: re.Match) -> str:
        nonlocal n
        h = hours.get(m.group(1).lower())
        if h is None:
            return m.group(0)
        n += 1
        return f"{h:g}"
    return _HOURS.sub(sub, answer), n


def marks_note(original_user: str) -> str:
    """A line the local side may put above a split plan: the student's marks, weakest first."""
    m = marks_of(original_user)
    if not m:
        return ""
    order = sorted(m, key=lambda k: (m[k], k))
    return ("Your marks: " + ", ".join(f"{k} {m[k]:g}" for k in order)
            + ". The hours below give more time to the subjects with lower marks.\n\n")


def spans_in(prompt: str, text: str, spans: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """The router finds PII spans in the request text; the prompt may put school-tool data in front of it
    ("Data from school tools: ... Request: <text>", prompts.user_prompt). Shift the spans to where the request
    sits in the prompt. Found 21 Dec 2026 by the Presidio/NeMo comparison: unshifted spans masked the wrong
    characters on 20 dev report-comment requests; the hard scrub then blocked them (no leak, but no cloud).
    No test or hold-out request was affected."""
    if not spans or prompt == text or not text:
        return spans
    off = prompt.rfind(text)
    if off < 0:
        return spans   # cannot align; the hard scrub still checks what leaves
    return [(s + off, e + off, t) for s, e, t in spans]


def redact(text: str, spans: list[tuple[int, int, str]], records: str = DEFAULT_RECORDS) -> Redaction:
    counters: dict[str, int] = {}
    seen: dict[str, str] = {}
    mapping: dict[str, str] = {}
    out, last = [], 0
    for s, e, typ in sorted(spans):
        original = text[s:e]
        if original not in seen:
            counters[typ] = counters.get(typ, 0) + 1
            seen[original] = f"[{typ}_{counters[typ]}]"
            mapping[seen[original]] = original
        out.append(text[last:s])
        out.append(seen[original])
        last = e
    out.append(text[last:])
    red = "".join(out)
    red2 = _AGE.sub(_age_band, red)
    red3 = generalise_records(red2, records)
    cats = sorted(counters) + (["AGE"] if red2 != red else []) + (["RECORDS"] if red3 != red2 else [])
    return Redaction(red3, mapping, cats)


def restore(text: str, mapping: dict[str, str]) -> str:
    for ph, orig in mapping.items():
        text = text.replace(ph, orig)
    return text


def hard_scrub(payload: str, scanner: PIIScanner, known: list[str]) -> list[str]:
    """Return the identifier types still present. Empty list = clean."""
    found = []
    for typ, rx in _PII_PATTERNS:
        if rx.search(payload):
            found.append(typ)
    for name in scanner.roster:
        if roster_regex(name).search(payload):
            found.append("ROSTER_NAME")
            break
    low = payload.lower()
    for k in known:
        if k and k.lower() in low:
            found.append("KNOWN_IDENTIFIER")
            break
    return found


class EgressBlocked(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class EgressGuard:
    policy: dict[str, Any]
    scanner: PIIScanner
    log_path: Path | None = None
    records: list[dict[str, Any]] = field(default_factory=list)

    def send(self, option: Option, labels: Labels, req: Request, system: str, user: str,
             call: Callable[[str, str], TierResult]) -> TierResult:
        ok, rule = check_egress(labels, req, self.policy, option)
        if not ok:
            self._log(option, None, [], "blocked", rule)
            raise EgressBlocked(rule)

        mapping: dict[str, str] = {}
        cats: list[str] = []
        payload = user
        split = False
        if option == Option.T3R:
            r = redact(user, spans_in(user, req.text, labels.pii_spans))
            payload, mapping, cats = r.text, r.mapping, r.categories
            subjects = generalised_subjects(payload)
            split = labels.task == "study_plan" and bool(subjects) and bool(marks_of(user))
            if split:
                payload += split_instruction(subjects)

        known = list(mapping.values()) + ([req.student_id] if req.student_id else [])
        # Parts of redacted names ("Rahul" from "Rahul Verma") must not slip through either.
        known += [tok for ph, v in mapping.items() if ph.startswith("[PERSON")
                  for tok in v.split() if len(tok) >= 3]
        left = hard_scrub(system + "\n" + payload, self.scanner, known)
        if left:
            self._log(option, payload, cats, "blocked", "egress.scrub:" + ",".join(left))
            raise EgressBlocked("egress.scrub:" + ",".join(left))

        res = call(system, payload)
        if mapping:
            res.text = restore(res.text, mapping)
        if split:
            res.text = marks_note(user) + fill_hours(res.text, user)[0]
        res.meta["egress"] = {"dest": option.value, "redacted": cats,
                              "sha256": hashlib.sha256(payload.encode()).hexdigest()[:16]}
        self._log(option, payload, cats, "sent", rule)
        return res

    def _log(self, option: Option, payload: str | None, cats: list[str], status: str, rule: str) -> None:
        rec = {"t": time.time(), "dest": option.value, "status": status, "rule": rule, "redacted": cats,
               "sha256": hashlib.sha256(payload.encode()).hexdigest()[:16] if payload else None}
        self.records.append(rec)
        if self.log_path:
            Path(self.log_path).parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a") as f:
                f.write(json.dumps(rec) + "\n")
