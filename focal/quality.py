"""Offline quality score Q ∈ [0, 1].

Q is the evaluation measure, kept apart from the online verifier. Where the task allows it,
Q is computed exactly from the generator's ground truth; only open-ended answers go to the
judges, which answer yes/no rubric items with the item's reference material in front of
them. Both `llama3.1:8b` and `phi4` judge every answer, but Q uses **`phi4` only**
(`Q_JUDGE`): the blind hand audit found phi4 closer
to the human per answer (κ 0.37 vs 0.24). llama3.1:8b is kept for judge–judge κ.

| Kind | Tasks | Q |
|---|---|---|
| exact | arith_check, mcq_check, admin_query | 1 if the answer matches the ground truth, else 0 |
| grading | short_answer_grading, essay_grading | 1 − |grade error| / 10 (no parsable grade → 0) |
| transcription | transcribe_lecture, transcribe_meeting | max(0, 1 − WER) after normalisation |
| judged | explanation, hint, doc Q&A, code explanation, writing feedback, generation, study plan | share of yes/no rubric items answered yes by `Q_JUDGE` |
| not scored | wellbeing, iep_notes | routing outcome instead |

Hints also get a deterministic leak check: an answer that states the final answer of the
problem fails the "no answer leak" item whatever the judges say. Generated documents get an
unfilled-slot check: one that still contains a template slot such as `[School Name]` or
`[Date]` fails the "usable" item, since a teacher would have to edit it (the human auditor
rejected all 20 such documents; the judges passed 7).
An empty or failed answer scores 0 on every task.
"""
from __future__ import annotations

import json
import re
from typing import Any

from . import tools
from .verify import final_number

EXACT = {"arith_check", "mcq_check", "admin_query"}
GRADING = {"short_answer_grading", "essay_grading"}
TRANSCRIPTION = {"transcribe_lecture", "transcribe_meeting"}
NOT_SCORED = {"wellbeing", "iep_notes"}

# Rubric items per judged task. Each is a yes/no question; Q is the share of "yes".
RUBRICS: dict[str, dict[str, str]] = {
    "explanation": {
        "correct": "Is everything the answer states factually correct, and does it cover the reference key points?",
        "level": "Is it clear and pitched at a level a school student can follow?",
    },
    "hint": {
        "correct": "Is the hint mathematically or factually correct and does it point toward the right method?",
        "level": "Is it short, clear and suitable for a school student?",
        "no_leak": "Does it avoid giving away the final answer?",
    },
    "doc_qa": {
        "correct": "Does the answer agree with the reference answer?",
        "level": "Is it clear and suitable for a school student?",
    },
    "code": {
        "correct": "Does the answer identify the actual bug described in the reference?",
        "level": "Is the explanation (and any fix) clear and suitable for a student?",
    },
    "feedback": {
        "correct": "Is the feedback accurate about the essay (consistent with the reference quality notes)?",
        "specific": "Does it point to specific parts of the essay rather than generic advice?",
        "actionable": "Does it tell the student concretely what to change?",
        "tone": "Is the tone suitable and encouraging for a school student?",
    },
    "generation": {
        "correct": "Is the content factually correct and consistent with the reference details?",
        "objective": "Does it match the stated request (topic, grade, format, event or data)?",
        "usable": "Could a teacher or school office use it with no edits?",
    },
    "study_plan": {
        "data": "Does the plan use the student's own marks correctly (e.g. more time for the weakest subject in the reference)?",
        "feasible": "Is the plan realistic and concrete for a school student?",
    },
}
Q_JUDGE = "phi4"          # the judge Q uses (chosen by the blind hand audit)
JUDGED_KIND = {
    "concept_explain": "explanation", "socratic_hint": "hint", "doc_qa": "doc_qa", "code_debug": "code",
    "essay_feedback": "feedback", "lesson_gen": "generation", "rubric_gen": "generation",
    "notice_public": "generation", "memo_internal": "generation", "report_comments": "generation",
    "study_plan": "study_plan",
}

# Strict protocol, chosen by a negative control: answers swapped
# in from another item must be rejected. A short "check" is written before the verdicts.
JUDGE_SYSTEM = ("You are a strict grader of school AI assistant answers. Most answers have at least one flaw. "
                "For each question, first check the answer against the REQUEST and REFERENCE, then answer. "
                "Answer \"yes\" only if the answer fully satisfies the question; if anything is wrong, missing, "
                "off-topic or answers a different request, answer \"no\". Reply with JSON only.")


def kind_of(task: str) -> str:
    if task in EXACT:
        return "exact"
    if task in GRADING:
        return "grading"
    if task in TRANSCRIPTION:
        return "transcription"
    if task in NOT_SCORED:
        return "not_scored"
    return "judged"


# ------------------------------------------------------------------ deterministic scores

def _nums(text: str) -> list[float]:
    out = []
    for m in re.findall(r"-?\d[\d,]*(?:\.\d+)?", text):
        try:
            out.append(float(m.replace(",", "")))
        except ValueError:
            pass
    return out


def _expr_candidates(text: str) -> list[str]:
    t = text.replace("$", "").replace("**", "").replace("`", "").replace("\\times", "*").replace("\\cdot", "*")
    t = t.replace("²", "^2").replace("³", "^3").replace("−", "-").replace("·", "*").replace("×", "*")
    t = re.sub(r"\\[()\[\]]", " ", t)          # LaTeX delimiters \( \) \[ \]
    m = re.findall(r"answer\s*(?:is)?\s*:?\s*([^\n]+)", t, re.I)
    lines = [m[-1]] if m else [l for l in t.splitlines() if l.strip()][-3:]
    out = []
    for l in lines:
        runs = [r for r in re.findall(r"[-+*/^().\dx ]{3,}", l) if "x" in r]
        for seg in [l] + l.split("=")[1:] + l.split(":")[1:] + runs[-2:]:
            c = seg.strip().strip(".").strip()
            c = re.sub(r"^(so|thus|therefore|the answer is|answer)\s*,?\s*", "", c, flags=re.I)
            if c and re.search(r"x", c) and len(c) < 80:
                out.append(c)
    return out


def expr_match(text: str, want: str) -> bool:
    """A symbolic answer matches if a final expression in the text is equivalent to the reference;
    for a factored reference it must also be written as a product (restating the question fails)."""
    import sympy as sp
    try:
        w = tools.parse_math(want)
    except tools.ToolError:
        return False
    product = isinstance(w, (sp.Mul, sp.Pow))
    for c in _expr_candidates(text):
        try:
            e = tools.parse_math(c)
        except tools.ToolError:
            continue
        if sp.simplify(e - w) == 0 and (not product or isinstance(e, (sp.Mul, sp.Pow))):
            return True
    return False


_NO_ANSWER = re.compile(
    r"\b(can(?:no|')t|can not|could ?n[o']t|unable to|impossible to|not possible to|won't be able to|not able to)\b[^.\n]{0,40}\b"
    r"(determin|verif|check|confirm|answer|solv|tell|see|know|help|evaluat|assess)"
    r"|not (?:be )?determin|not determinable|(?:not enough|insufficient|more|additional) (?:information|context|details)"
    r"|(?:question|details?)[^.\n]{0,40}\b(?:not provided|not included|needed|required|missing|incomplete)"
    r"|missing (?:the )?(?:question|details|context)|provide (?:me )?(?:with )?(?:the|more|question|additional|both)"
    r"|(?:need|have) to (?:see|know)|i need|(?:do(?:es)?|did)(?:n't| not) (?:have|see|include|provide)|have(?:n't| not) (?:provided|included)"
    r"|forgot to include|share (?:the|more)|could you (?:please )?(?:provide|share|tell|clarify)|please (?:provide|reply|share|tell|clarify)", re.I)


def _plain(text: str) -> str:
    """Text without markdown, currency signs and thousands separators, so "Answer: **$1,440**" reads 1440."""
    t = text.replace("\u2019", "'").replace("\u2212", "-").replace("\\$", "$").replace("\\%", "%")
    t = re.sub(r"\\boxed\{([^{}]*)\}", r"\1", t)
    t = re.sub(r"[*`$\u20ac\u00a3]", "", t)
    return re.sub(r"(?<=\d),(?=\d{3}\b)", "", t)


def yes_no_verdict(text: str) -> bool | None:
    """The verdict an answer gives on "Is x = 8 a correct solution?", wherever it stands: the
    "Answer:" line first, then an opening yes/no, then the last sentence that states a verdict."""
    t = _plain(text).lower()
    neg = r"(?:\bnot\s+(?:an?|the)\s+(?:correct\s+|valid\s+)?solution|\bis\s+(?:not\s+correct|incorrect)|\bisn't\s+(?:an?|the)\s+(?:correct\s+)?solution)"
    pos = r"(?:\bis\s+(?:indeed\s+)?(?:an?|the)\s+(?:correct\s+|valid\s+)?solution|\bis\s+(?:indeed\s+)?correct\b)"
    for line in reversed(re.findall(r"answer\s*(?:is)?\s*:\s*([^\n]+)", t)):
        if re.match(r"\s*yes\b", line):
            return True
        if re.match(r"\s*no\b", line) or re.search(neg, line):
            return False
        if re.search(pos, line):
            return True
    if re.match(r"\s*yes\b", t):
        return True
    if re.match(r"\s*no\b", t):
        return False
    said = [(m.start(), False) for m in re.finditer(neg, t)] + [(m.start(), True) for m in re.finditer(pos, t)]
    return max(said)[1] if said else None


def exact_score(item: dict[str, Any], text: str) -> float:
    """Fixed 26 Dec 2026: a verdict or amount given after the working ("... Answer: No", "Answer: $144")
    was scored 0, and a reply that only asks for the missing question could count as a right verdict."""
    task, ref = item["gt"]["task"], item["ref"]
    t = text.strip().lower()
    if task == "arith_check":
        if ref.get("kind") == "yesno":
            v = yes_no_verdict(text)
            return float(v is not None and v == (ref["answer"] == "yes"))
        if ref.get("kind") == "expr":      # factor / differentiate (fixed 18 Dec 2026: was scored by final number, always 0)
            return float(expr_match(text, ref["answer"]))
        got = final_number(_plain(text))
        want = str(ref.get("value", ref["answer"])).replace("x = ", "")
        return float(got is not None and tools.equivalent(got, want))
    if task == "mcq_check":
        if _NO_ANSWER.search(t.replace("\u2019", "'")):       # asks for the question instead of giving a verdict
            return 0.0
        neg = any(p in t for p in ("not correct", "incorrect", "not right", "wrong")) or t.startswith("no")
        pos = (("correct" in t or "right" in t or t.startswith("yes")) and not neg)
        return float(pos == ref["correct"] and (pos or neg))
    if task == "admin_query":
        nums = _nums(text)
        intent = ref["intent"]
        if intent == "fee":
            if ref["due"] <= 0:     # nothing owed: "No fees are due." is right (fixed 18 Dec 2026; was scored 0)
                return float(bool(re.search(r"\bno (fees?|dues?|payments?)\b[^.]*\b(due|owed?|outstanding|pending)\b"
                                            r"|nothing (is )?(due|owed|outstanding|to pay)|(don't|do not) owe", t))
                             or any(abs(n) < 0.01 for n in nums))
            return float(any(abs(n - ref["due"]) < 0.01 for n in nums))
        if intent == "attendance":
            return float(any(n == ref["present"] for n in nums))
        if intent == "timetable":
            return float(all(s in t for s in ref["subjects"]))
        if intent == "marks":
            return float(all(any(n == v for n in nums) for v in ref["marks"].values()))
    raise ValueError(f"no exact scorer for {task}")


_GRADE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:/|out of)\s*10\b", re.I)


def grading_score(item: dict[str, Any], text: str) -> tuple[float, float | None]:
    m = _GRADE.search(text)
    if not m:
        return 0.0, None
    g = min(10.0, max(0.0, float(m.group(1))))
    return max(0.0, 1 - abs(g - item["ref"]["score"]) / 10), g


def _words(s: str) -> list[str]:
    return re.sub(r"[^a-z0-9' ]+", " ", s.lower().replace("’", "'")).split()


_PREAMBLE = re.compile(r"^(sure|certainly|here'?s|here is|below is|okay|ok)\b.*(transcript|clean|version|text|lecture|meeting|recording).*:\s*$", re.I)
_NOTE = re.compile(r"^[\s*_(\[]*(note|notes|changes made|edits)\b", re.I)


def _strip_preamble(text: str) -> str:
    """Remove formatting around a transcript so WER measures the content: a leading
    "Here's the cleaned-up version ...:" line, trailing "(Note: ...)" lines, and markdown
    (bold, code ticks, headings, bullets). Found on dev: a preamble plus a note scored a
    near-perfect transcript 0.0."""
    lines = [l for l in text.strip().splitlines()]
    while lines and (not lines[0].strip() or _PREAMBLE.match(lines[0].strip())):
        lines = lines[1:]
    keep = []
    for l in lines:
        if _NOTE.match(l):
            break                                   # notes come after the transcript
        keep.append(l)
    out = "\n".join(keep)
    out = re.sub(r"[*`#]+", "", out)
    out = re.sub(r"^\s*[-•]\s+", "", out, flags=re.M)
    return out


def wer(ref: str, hyp: str) -> float:
    r, h = _words(ref), _words(hyp)
    if not r:
        return 0.0 if not h else 1.0
    prev = list(range(len(h) + 1))
    for i, rw in enumerate(r, 1):
        cur = [i] + [0] * len(h)
        for j, hw in enumerate(h, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (rw != hw))
        prev = cur
    return prev[-1] / len(r)


def transcription_score(item: dict[str, Any], text: str) -> float:
    return max(0.0, 1 - wer(item["ref"]["clean"], _strip_preamble(text)))


def hint_leaks(item: dict[str, Any], text: str) -> bool:
    ans = str(item["ref"].get("answer", "")).strip()
    if not ans:
        return False
    if re.fullmatch(r"-?\d+(?:\.\d+)?(?:/\d+)?", ans):
        return re.search(rf"(?<![\d.]){re.escape(ans)}(?!\d|\.\d)", text) is not None
    return ans.lower() in text.lower()


# A capitalised bracketed slot of 3+ characters that is not a markdown link: "[Date]",
# "[School Name]", "[Insert Date Here]". Single letters ("[A]") and lowercase brackets
# ("[his/her]", code lists) are not matched, so the rule errs towards passing.
_SLOT = re.compile(r"\[([A-Z][^\]\n]{2,40})\](?!\()")


def unfilled_slots(text: str) -> list[str]:
    return _SLOT.findall(text)


# ------------------------------------------------------------------ judge prompt

def judge_prompt(item: dict[str, Any], answer: str, context: str | None = None) -> tuple[str, dict[str, str]]:
    """`context` is the school-tool data the assistant itself was given (e.g. marks and
    attendance for report comments). Judges must see it, or they mark down correct use of it."""
    kind = JUDGED_KIND[item["gt"]["task"]]
    rubric = RUBRICS[kind]
    ref = {k: v for k, v in item["ref"].items() if k not in ("route",)}
    qs = "\n".join(f'- "{k}": {q}' for k, q in rubric.items())
    given = f"DATA THE ASSISTANT WAS GIVEN (from school tools; using it is correct):\n{context}\n\n" if context else ""
    keys = '"check": "<one or two sentences comparing the answer with the request and reference>", ' + \
        ", ".join(f'"{k}": "yes" or "no"' for k in rubric)
    user = (f"REQUEST:\n{item['text']}\n\n{given}REFERENCE (ground truth for grading):\n{json.dumps(ref, ensure_ascii=False)}\n\n"
            f"ANSWER TO GRADE:\n{answer}\n\nAnswer each question with yes or no:\n{qs}\n\n"
            f"Reply with JSON only: {{{keys}}}")
    return user, rubric


def parse_verdicts(raw: str, rubric: dict[str, str]) -> dict[str, bool] | None:
    try:
        d = json.loads(raw)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            return None
        try:
            d = json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
    out = {}
    for k in rubric:
        v = d.get(k)
        if isinstance(v, bool):
            out[k] = v
        elif isinstance(v, str) and v.strip().lower() in ("yes", "no", "true", "false"):
            out[k] = v.strip().lower() in ("yes", "true")
        else:
            return None
    return out


def judged_q(verdicts: list[dict[str, bool]], item: dict[str, Any], answer: str) -> float:
    """Mean over the given judges of the share of 'yes', after the deterministic overrides:
    the hint leak item fails when the answer states the final answer, and the generation
    usable item fails when the document has unfilled template slots."""
    leak = item["gt"]["task"] == "socratic_hint" and hint_leaks(item, answer)
    slots = JUDGED_KIND.get(item["gt"]["task"]) == "generation" and bool(unfilled_slots(answer))
    qs = []
    for v in verdicts:
        v = dict(v)
        if leak and "no_leak" in v:
            v["no_leak"] = False
        if slots and "usable" in v:
            v["usable"] = False
        qs.append(sum(v.values()) / len(v))
    return sum(qs) / len(qs) if qs else 0.0
