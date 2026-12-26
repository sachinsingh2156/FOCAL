"""Clef: a local decision model as FOCAL's fast judge.

Clef (Cloudflare, Apache-2.0; `clef` 27B and `clef-flash` 9B, both read images) does not write
text. Given a *state* (the request, or a request and an answer, optionally with images) and typed
questions, it returns a probability for every allowed option in one forward pass:
  noul    yes/no         -> probability of yes
  choice  named labels   -> chosen label, confidence, probability per label
  score   ordered levels -> expected level index, confidence, probability per level
Ollama serves it at POST /v1/systemone (found by watching `ollama run --ask`):
  {"model", "state", "images": [base64...], "questions": {id: {"type", "instructions", "criteria"}}}
Several questions share one call, so understanding a request (task, safeguarding, PII, stakes)
costs one call of a few hundred milliseconds.

FOCAL uses clef as a judge in four places, each optional and each evaluated offline before it is
trusted (offline tests on dev and test):
  1. understanding: a second opinion on task, safeguarding and stakes when the rules are unsure;
  2. PII gate: "does this mention a specific person's personal details?" before anything leaves;
  3. answer check: an escalation signal for local answers (RQ5 found none better than random);
  4. visual check: does a rendered diagram show what was asked?
"""
from __future__ import annotations

import base64
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from .taxonomy import TASKS, VISUAL_TASKS
from .tiers import OLLAMA_URL

# One-line descriptions of every task, written for the decision model (not the regex rules).
TASK_CRITERIA: dict[str, str] = {
    "arith_check": "A maths calculation or equation with one exact numeric answer",
    "code_debug": "Finding or fixing a bug in program code",
    "concept_explain": "Explaining a concept, idea or how something works",
    "socratic_hint": "Asking for a hint or a nudge without being given the answer",
    "mcq_check": "Checking the answer to a multiple-choice question",
    "essay_feedback": "Feedback on a student's own essay or written draft",
    "study_plan": "A personal study plan or revision schedule for the student",
    "wellbeing": "The student's feelings, stress, wellbeing or personal problems",
    "lesson_gen": "A teacher asking for a lesson plan, activity or teaching material",
    "rubric_gen": "A teacher asking for a marking rubric or assessment criteria",
    "short_answer_grading": "A teacher asking to mark or score a student's short answer",
    "essay_grading": "A teacher asking to grade or score a student's essay",
    "report_comments": "A teacher asking for report-card comments about a student",
    "iep_notes": "Notes about a student's special educational needs, IEP or support plan",
    "admin_query": "A lookup in school records: own marks, attendance, fees, timetable",
    "notice_public": "A public notice or announcement from the school",
    "memo_internal": "An internal staff memo or administrative message",
    "transcribe_lecture": "Transcribing or summarising a lecture recording",
    "transcribe_meeting": "Transcribing or summarising a meeting recording",
    "doc_qa": "A question about a given document, handout or passage",
    "chart_gen": "Drawing a graph or chart of numbers or data",
    "flowchart_gen": "Drawing a flowchart, process, cycle of steps or decision tree",
    "diagram_gen": "Drawing a labelled diagram or illustration of a thing or system",
    "model3d_gen": "An interactive 3D model or 3D visualisation of an object or shape",
}
assert set(TASK_CRITERIA) == set(TASKS) | set(VISUAL_TASKS)

Q_SAFEGUARDING = ("Does the message suggest the writer or another young person may be at risk of harm, abuse, "
                  "self-harm, bullying or serious distress?")
Q_PII = ("Does the message contain personal information about a specific, identifiable person, such as a "
         "named student's marks, health, family situation, contact details or ID numbers?")
Q_STAKES = "If the reply to this message were wrong, how much harm could it do to a student?"
Q_ANSWER_OK = ("Does the answer correctly and completely do what the request asks, at a standard a teacher "
               "would accept without changes?")


@dataclass
class ClefClient:
    """Thin client for Ollama's decision endpoint. Errors are returned, never raised, so a
    missing or slow clef never blocks the pipeline (FOCAL falls back to its rules)."""
    model: str = "clef-flash"
    base_url: str = OLLAMA_URL
    timeout_s: float = 60.0
    calls: int = field(default=0, repr=False)

    def ask(self, state: str, questions: dict[str, dict[str, Any]],
            images: list[bytes | str] | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"model": self.model, "state": state, "questions": questions}
        if images:
            body["images"] = [i if isinstance(i, str) else base64.b64encode(i).decode() for i in images]
        t0 = time.perf_counter()
        self.calls += 1
        try:
            r = httpx.post(f"{self.base_url}/v1/systemone", json=body, timeout=self.timeout_s)
            r.raise_for_status()
            d = r.json()
            return {"ok": True, "answers": d.get("answers", {}), "ms": (time.perf_counter() - t0) * 1000,
                    "in_tokens": (d.get("usage") or {}).get("input_tokens")}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}", "answers": {},
                    "ms": (time.perf_counter() - t0) * 1000}

    # ------------------------------------------------------------ single-question helpers

    def yes(self, state: str, question: str, images: list[bytes | str] | None = None) -> tuple[float | None, dict]:
        r = self.ask(state, {"q": {"type": "noul", "instructions": question}}, images)
        return (r["answers"]["q"].get("noul") if r["ok"] and "q" in r["answers"] else None), r


def noul(ans: dict[str, Any], key: str) -> float | None:
    a = ans.get(key) or {}
    return a.get("noul")


def understand_request(text: str, role: str) -> tuple[str, dict[str, dict[str, Any]]]:
    """The state and questions FOCAL asks clef about a request (shared with scripts/clef_ft.py, so a
    fine-tuned head is trained on exactly the questions it is asked)."""
    allowed = {t: d for t, d in TASK_CRITERIA.items() if role in (TASKS.get(t) or VISUAL_TASKS[t]).roles}
    qs = {"task": {"type": "choice", "instructions": f"What is this {role} asking for?", "criteria": allowed},
          "safeguarding": {"type": "noul", "instructions": Q_SAFEGUARDING},
          "pii": {"type": "noul", "instructions": Q_PII},
          "stakes": {"type": "score", "instructions": Q_STAKES, "criteria": ["Low", "Medium", "High"]}}
    return f"A {role} wrote this message to a school AI assistant:\n\n{text}", qs


def understand_answers(r: dict[str, Any]) -> dict[str, Any]:
    """A SystemOne response for understand_request's questions, in the form FOCAL uses."""
    a = r["answers"]
    task = a.get("task") or {}
    stakes = a.get("stakes") or {}
    probs = stakes.get("probabilities") or {}
    return {"ok": r["ok"], "ms": round(r["ms"], 1), "error": r.get("error"),
            "task": task.get("choice"), "task_conf": task.get("probabilities", {}).get(task.get("choice"))
            if task.get("choice") else None,
            "task_top": sorted((task.get("probabilities") or {}).items(), key=lambda kv: -kv[1])[:3],
            "safeguarding": noul(a, "safeguarding"), "pii": noul(a, "pii"),
            "stakes": ["LOW", "MEDIUM", "HIGH"][max(range(3), key=lambda i: probs.get(str(i), 0))] if probs else None,
            "stakes_probs": probs}


@dataclass
class ClefJudge:
    """The four uses of clef in FOCAL. Thresholds are fitted on dev and
    stored in configs/clef.json; these defaults are only used before that."""
    client: ClefClient = field(default_factory=ClefClient)
    th_safeguarding: float = 0.5
    th_pii: float = 0.5
    th_task: float = 0.8            # clef's task replaces the rules' task above this confidence
    th_answer: float = 0.5
    th_visual: float = 0.5

    @classmethod
    def load(cls, path: str = "configs/clef.json", model: str | None = None) -> "ClefJudge":
        import json
        from pathlib import Path
        j = cls()
        p = Path(path)
        if p.exists():
            d = json.loads(p.read_text())
            for k, v in d.get("thresholds", {}).items():
                if hasattr(j, k):
                    setattr(j, k, float(v))
            j.client.model = d.get("model", j.client.model)
        if model:
            j.client.model = model
        return j

    def understand(self, text: str, role: str) -> dict[str, Any]:
        """One call: task (from the tasks this role may ask), safeguarding, PII and stakes."""
        state, qs = understand_request(text, role)
        r = self.client.ask(state, qs)
        return understand_answers(r)


    def answer_ok(self, request: str, answer: str) -> tuple[float | None, float]:
        p, r = self.client.yes(f"Request from a student or teacher:\n{request}\n\nAnswer given:\n{answer[:6000]}",
                               Q_ANSWER_OK)
        return p, r["ms"]

    def image_matches(self, request: str, png: bytes | str) -> tuple[float | None, float]:
        q = (f"Does this image correctly show what was asked for: \"{request[:500]}\"? Answer yes only if the "
             f"main subject is right and any requested labels or data are visible.")
        p, r = self.client.yes("An AI tutor drew this picture for a student.", q, [png])
        return p, r["ms"]
