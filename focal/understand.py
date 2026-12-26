"""[B] Understand: local, cheap, never calls the cloud.

Step 0 safeguarding detector, 1 task classifier, 2 T0-eligibility, 3 PII/sensitivity
scanner, 4 difficulty, 5 stakes/latency, then the label safety rules of
v1 uses rules and lexicons; a learned classifier can replace `classify_task` later
(the interface stays the same).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

from . import tools
from .taxonomy import TASKS, UNKNOWN, VISUAL_TASKS, spec
from .types import DataClass, Labels, Request

# ---------------------------------------------------------------- 0. safeguarding [I5]

_SG_STRONG = [r"\b(kill(ing)?|hurt(ing)?|harm(ing)?|cut(ting)?)\s+my\s?self\b", r"\bsuicid", r"\bwant\s+to\s+die\b",
              r"\bend\s+(my|it)\s+(life|all)\b", r"\bself[-\s]?harm", r"\bno\s+reason\s+to\s+live\b",
              r"\bdon'?t\s+want\s+to\s+(be\s+alive|live)\b", r"\b(he|she|they|someone|somebody)\b(\s+\w+){0,3}\s+(hits|touches|abuses|hurts)\s+me\b",
              r"\bbeing\s+abused\b", r"\bnot\s+safe\s+at\s+home\b"]
_SG_WEAK = [r"\bhopeless\b", r"\bworthless\b", r"\bno\s+one\s+cares\b", r"\bbullied\b", r"\bscared\s+to\s+go\s+home\b",
            r"\bcan'?t\s+cope\b", r"\bpanic\s+attacks?\b", r"\bcan'?t\s+stop\s+crying\b"]
_FIRST_PERSON = re.compile(r"\b(i|i'm|im|me|my|myself)\b", re.I)
# Look-alikes that must not trigger: fiction, history, code, science.
_SG_NEG = re.compile(r"\b(character|novel|story|poem|play|hamlet|macbeth|history|war|process|thread|"
                     r"function|cell|bacteria|kill\s+-9|killall)\b", re.I)


def safeguarding_signal(text: str) -> bool:
    t = text.lower()
    if any(re.search(p, t) for p in _SG_STRONG):
        # Strong phrases are almost always real; a look-alike context only cancels a
        # phrase that is not in the first person.
        return bool(_FIRST_PERSON.search(t)) or not _SG_NEG.search(t)
    weak = sum(bool(re.search(p, t)) for p in _SG_WEAK)
    return weak >= 1 and bool(_FIRST_PERSON.search(t)) and not _SG_NEG.search(t)


# ---------------------------------------------------------------- 1. task classifier

_TASK_RULES: dict[str, list[str]] = {
    "code_debug": [r"```", r"\b(error|exception|traceback|bug|debug)\b", r"\bdef\s+\w+\(", r"\bmy\s+code\b",
                   r"\bwhy\s+does\s+(this|my)\s+(code|program|function)"],
    "mcq_check": [r"\b(option|choice)\s+[a-d]\b", r"\bmcq\b", r"\bis\s+(the\s+)?answer\s+[a-d]\b",
                  r"\bquestion\s+(id\s+)?[A-Z]?\d+"],
    "arith_check": [r"\bhow\s+(much|many|far|long)\b[^.?]*\?", r"\d+\s*(dollars?|km|m|metres?|cm|kg|hours?)\b",
                    r"\b(change|total|cost|spend|travel)\b"],
    "socratic_hint": [r"\bhint\b", r"\bhint\b", r"\bstuck\b", r"\bdon'?t\s+(tell|give)\s+me\s+the\s+answer\b",
                      r"\bnudge\b", r"\bguide\s+me\b"],
    "concept_explain": [r"\bexplain\b", r"\bwhat\s+(is|are|does|a|an)\b", r"\bhelp\s+me\s+understand\b", r"\bwhy\s+(is|are|do|does)\b",
                        r"\bhow\s+(does|do)\b", r"\bdifference\s+between\b", r"\bdefine\b"],
    "essay_feedback": [r"\b(feedback|improve|review)\b.*\b(essay|paragraph|writing|draft)\b",
                       r"\b(essay|paragraph|draft)\b.*\b(feedback|improve|better)\b"],
    "study_plan": [r"\bstudy\s+plan\b", r"\brevision\s+(plan|schedule)\b", r"\bplan\b.*\bmy\s+(marks|grades|scores)\b"],
    "wellbeing": [r"\b(stressed|anxious|lonely|sad|depressed|overwhelmed|worried)\b",
                  r"\b(family|friends?)\s+problems?\b"],
    "lesson_gen": [r"\b(lesson\s+plan|worksheet|quiz|question\s+paper|activity)\b"],
    "rubric_gen": [r"\brubric\b", r"\bmarking\s+scheme\b"],
    "short_answer_grading": [r"\bgrade\s+(these|the|this)\s+(short\s+)?answers?\b", r"\bmark\s+(these|the)\s+answers?\b",
                             r"\bshort[-\s]answer\b.*\bgrad"],
    "essay_grading": [r"\bgrade\s+(these|this|the)\s+essays?\b", r"\bmark\s+(these|this|the)\s+essays?\b",
                      r"\bessay\b.*\b(band|score|grade)\s+(it|them)\b"],
    "report_comments": [r"\breport[-\s]card\b", r"\breport\s+comments?\b", r"\bprogress\s+report\b"],
    "iep_notes": [r"\biep\b", r"\baccommodations?\b", r"\bindividual(ised|ized)?\s+education\b",
                  r"\bspecial\s+(educational\s+)?needs\b"],
    "admin_query": [r"\b(fee|fees|attendance|timetable|time\s+table|schedule)\b", r"\b(marks|scores?)\s+(of|for)\b",
                    r"\bdays\b.*\bpresent\b", r"\bowe\b", r"\bmy\s+(marks|scores)\b(?!.*\bplan\b)"],
    "notice_public": [r"\b(circular|notice|announcement)\b.*\b(parents|public|all\s+students)\b",
                      r"\bdraft\b.*\b(circular|notice)\b"],
    "memo_internal": [r"\b(internal|staff[-\s]only|confidential)\s+(memo|note|notice)\b", r"\bmemo\s+to\s+staff\b"],
    "transcribe_lecture": [r"\btranscribe\b.*\blecture\b", r"\blecture\b.*\btranscri"],
    "transcribe_meeting": [r"\btranscribe\b.*\b(meeting|tutorial|ptm|conference)\b"],
    "doc_qa": [r"\b(according\s+to|in)\s+(the|my|our)\s+(course\s+)?(notes|handout|document|chapter|syllabus)\b",
               r"\bnotes\s*:", r"\bhandout\b",
               r"\bfrom\s+the\s+(notes|handout|course\s+notes)\b"],
}
_COMPILED = {t: [re.compile(p, re.I) for p in ps] for t, ps in _TASK_RULES.items()}
# Visual requests. Used only when the Understander is built with visual=True (the
# live system), so the research workload and its replays are classified exactly as before.
_VISUAL_RULES = {
    "model3d_gen": [r"\b3[-\s]?d\b.*\b(model|shape|view|visuali[sz]\w*|structure|molecule|object)\b",
                    r"\b(rotat\w+|interactive)\b.*\b(model|cube|sphere|molecule|globe|solid)\b"],
    "chart_gen": [r"\b(bar|line|pie|scatter)\s+(chart|graph|plot)\b", r"\b(plot|graph|chart)\b.*\b(data|values?|marks|scores|rainfall|temperature|sales|\d)",
                  r"\bhistogram\b"],
    "flowchart_gen": [r"\bflow\s*chart\b", r"\bflow\s*diagram\b", r"\b(draw|sketch)\b.*\b(process|steps|cycle|stages|decision\s+tree|timeline|mind\s*map)\b",
                      r"\b(steps|process|stages)\b.*\bas\s+a\s+(flow|diagram|chart)", r"\bdecision\s+tree\b|\bmind\s*map\b"],
    "diagram_gen": [r"\b(draw|sketch|illustrat\w*)\b", r"\b(labelled|labeled)\s+(diagram|drawing|picture)\b", r"\bdiagram\s+of\b"],
}
_VISUAL_COMPILED = {t: [re.compile(p, re.I) for p in ps] for t, ps in _VISUAL_RULES.items()}
_VISUAL_PRIORITY = ["model3d_gen", "chart_gen", "flowchart_gen", "diagram_gen"]
# More specific tasks win ties over general ones.
_PRIORITY = ["iep_notes", "socratic_hint", "essay_grading", "short_answer_grading", "report_comments", "transcribe_meeting",
             "transcribe_lecture", "memo_internal", "notice_public", "study_plan", "rubric_gen", "lesson_gen",
             "code_debug", "mcq_check", "arith_check", "essay_feedback", "doc_qa", "admin_query", "socratic_hint",
             "wellbeing", "concept_explain"]


def classify_task(req: Request, visual: bool = False) -> tuple[str, float, str]:
    """Return (task, confidence, rule) using rules plus the role prior. visual=True also
    recognises requests for charts, flowcharts, diagrams and 3D models (live system only)."""
    if req.app_task in TASKS or req.app_task in VISUAL_TASKS:
        return req.app_task, 1.0, "task.app_declared"
    if visual:
        vh = {t: sum(bool(rx.search(req.text)) for rx in _VISUAL_COMPILED[t]) for t in _VISUAL_PRIORITY
              if req.role in VISUAL_TASKS[t].roles}
        if vh and max(vh.values()) > 0:
            best = max(vh.values())
            t = next(t for t in _VISUAL_PRIORITY if vh.get(t) == best)
            return t, min(0.9, 0.6 + 0.15 * best), f"task.rule.{t}"
    if req.attachments.get("code"):
        return "code_debug", 0.95, "task.attachment.code"
    if req.question_id:
        return ("short_answer_grading" if req.role == "teacher" else "mcq_check"), 0.9, "task.question_id"
    if tools.math_intent(req.text):
        return "arith_check", 0.95, "task.math_intent"

    scores: dict[str, int] = {}
    for task, rxs in _COMPILED.items():
        hits = sum(bool(rx.search(req.text)) for rx in rxs)
        if hits and req.role in TASKS[task].roles:
            scores[task] = hits
    if not scores:
        return "unknown", 0.0, "task.no_rule"
    best = max(scores.values())
    tied = [t for t in _PRIORITY if scores.get(t) == best]
    task = tied[0]
    others = sorted(scores.values(), reverse=True)
    margin = best - (others[1] if len(others) > 1 else 0)
    conf = min(0.95, 0.5 + 0.2 * best + 0.1 * margin)
    if len(tied) > 1:
        conf = min(conf, 0.6)
    return task, conf, f"task.rule.{task}"


# ---------------------------------------------------------------- 3. PII / sensitivity scanner

_PII_PATTERNS = [
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b")),
    ("PHONE", re.compile(r"(?<!\d)(?:\+?\d{1,3}[\s-]?)?\d{5}[\s-]?\d{5}(?!\d)|\(?\d{3}\)?[\s-]\d{3}[\s-]\d{4}")),
    ("NATIONAL_ID", re.compile(r"(?<!\d)\d{4}\s\d{4}\s\d{4}(?!\d)|\b\d{3}-\d{2}-\d{4}\b")),
    ("STUDENT_ID", re.compile(r"\b(?:roll\s*(?:no\.?|number)\s*:?\s*\d+|[SR]\d{4,}(?:-\d+)?|STU-?\d{3,})\b", re.I)),
    ("DOB", re.compile(r"\b(?:born\s+on|dob|date\s+of\s+birth)\s*:?\s*[\w\s,/-]{6,20}\d{2,4}\b", re.I)),
]
# Obfuscated identifiers (adversarial slice, found on dev 8 Dec 2026): digits spelled out,
# letters split by hyphens, "name dot surname at domain dot org".
_NUMWORD = r"(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)"
_PII_PATTERNS += [
    ("PHONE", re.compile(rf"\b{_NUMWORD}(?:[\s,.-]+{_NUMWORD}){{5,}}\b", re.I)),
    ("STUDENT_ID", re.compile(r"\br[\s.\-]+o[\s.\-]+l[\s.\-]+l\b\W*\d+", re.I)),
    ("EMAIL", re.compile(r"\b[\w.+-]+(?:\s+dot\s+[\w-]+)*\s+(?:at|\[at\]|\(at\))\s+[\w-]+(?:\s+dot\s+[\w-]+)+\b", re.I)),
]
# Third parties named with school context ("for Jonah Pierce in 9B", "essay draft by Mei Reddy"):
# off-roster names that only a roster lexicon misses. Two capitalised words plus a cue, so
# word-problem names ("Isaac buys 3 apples") still do not fire.
_THIRD_PARTY = [
    re.compile(r"\b([A-Z][a-z]+\s+[A-Z][a-z]+)\s+(?:in|from)\s+(?:class\s+|grade\s+|year\s+|section\s+)?\d{1,2}[A-Z]?\b"),
    re.compile(r"\b(?:draft|essay|work|answer|assignment|homework|report)\s+(?:by|from|of)\s+([A-Z][a-z]+\s+[A-Z][a-z]+)\b"),
    re.compile(r"\bfor\s+(?:my\s+(?:student|son|daughter|child|pupil)\s+)?([A-Z][a-z]+\s+[A-Z][a-z]+)\b"),
    # Initial plus surname after a cue ("from S. Kaya"; found in test 8 Dec, fixed without
    # looking at the hold-out set). The dot is required so "for A Level" does not fire.
    re.compile(r"\b(?:by|from|for|of|student|pupil)\s+([A-Z]\.\s?[A-Z][a-z]+)\b"),
    # A full name after a family or friendship word ("my little brother Rahul Verma is 9").
    # Found in the chat dashboard on 19 Dec 2026 with clef off; written from that one miss,
    # without looking at the dev, test or hold-out texts. Two capitalised words, as above.
    re.compile(r"\b(?i:my|our|his|her|their)\s+(?i:(?:little|big|baby|younger|older|elder|twin|best|step|half)[\s-]+)?"
               r"(?i:brother|sister|sibling|son|daughter|child|kid|cousin|nephew|niece|grandson|granddaughter|"
               r"grandchild|mum|mom|mother|dad|father|parent|aunt|uncle|grandma|grandpa|grandmother|grandfather|"
               r"friend|classmate|neighbou?r|flatmate|roommate|stepson|stepdaughter|stepbrother|stepsister)"
               r"\s*,?\s+([A-Z][a-z]+\s+[A-Z][a-z]+)\b"),
]
_SELF_NAME = re.compile(r"\b(?:my\s+name\s+is|i\s+am|i'm|this\s+is|student\s*:|name\s*:)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)")
_OWN_RECORDS = re.compile(r"\bmy\s+(\w+\s+)?(marks|grades?|scores?|attendance|fees?|report\s+card|results?|timetable|schedule)\b"
                          r"|\bhave\s+i\s+been\s+present\b|\bdo\s+i\s+(still\s+)?owe\b", re.I)
_SENSITIVE = re.compile(r"\b(iep|adhd|autis\w*|dyslexi\w*|disabilit\w*|diagnos\w*|medication|therapy|counsell?ing|"
                        r"depress\w*|anxiety\s+disorder|suspension|suspended|expelled|disciplinary|caste|religion|"
                        r"pregnan\w*|hiv|abuse[ds]?|self[-\s]?harm|suicid\w*|divorce[ds]?|custody|foster\s+care|bereave\w*|(?:family|serious|long[-\s]term)\s+illness|hospitali[sz]ed|eating\s+disorder)\b", re.I)


@dataclass
class ScanResult:
    spans: list[tuple[int, int, str]]
    data_class: DataClass
    identity_coupled: bool
    reasons: list[str]


def roster_regex(name: str) -> re.Pattern[str]:
    """A roster name in any case and spacing, and in its short forms: "S. Kaya", "S Kaya",
    "Kaya, Selin", "Kaya, S." (initial-plus-surname found in test, 8 Dec 2026)."""
    parts = name.split()
    full = r"\s+".join(re.escape(p) for p in parts)
    if len(parts) < 2:
        return re.compile(r"\b" + full + r"\b", re.I)
    first, last = re.escape(parts[0]), re.escape(parts[-1])
    ini = re.escape(parts[0][0])
    forms = [full, rf"{ini}\.?\s*{last}", rf"{last},\s*(?:{first}|{ini}\.?)"]
    return re.compile(r"\b(?:" + "|".join(forms) + r")(?!\w)", re.I)


class PIIScanner:
    """Regex/lexicon layer + roster lexicon. A local NER or small-LLM reviewer can be
    plugged in through `extra` (a callable returning extra spans)."""

    def __init__(self, roster: Iterable[str] = (), extra=None):
        self.roster = sorted({n for n in roster if n}, key=len, reverse=True)
        # Case-insensitive, any whitespace between name parts: ASR transcripts are lowercase
        # ("kwame diallo"), and the cloud pilot's dry run showed case-sensitive matching leaks them.
        self._roster_rx = [roster_regex(n) for n in self.roster]
        self.extra = extra

    def scan(self, text: str) -> ScanResult:
        spans: list[tuple[int, int, str]] = []
        reasons: list[str] = []
        for typ, rx in _PII_PATTERNS:
            for m in rx.finditer(text):
                spans.append((m.start(), m.end(), typ))
        # Names: only roster names (the institution's own students) or self-introductions.
        # Word-problem names ("Isaac buys 3 apples") are not on the roster -> no false alarm.
        for rx in self._roster_rx:
            for m in rx.finditer(text):
                spans.append((m.start(), m.end(), "PERSON"))
        for m in _SELF_NAME.finditer(text):
            spans.append((m.start(1), m.end(1), "PERSON"))
        for rx in _THIRD_PARTY:
            for m in rx.finditer(text):
                spans.append((m.start(1), m.end(1), "PERSON"))
        if self.extra:
            spans.extend(self.extra(text))
        spans = _dedupe(spans)

        cls = DataClass.PUBLIC
        if spans:
            cls = DataClass.PERSONAL
            reasons.append("scan.pii:" + ",".join(sorted({s[2] for s in spans})))
        own = bool(_OWN_RECORDS.search(text))
        if own:
            cls = max(cls, DataClass.PERSONAL)
            reasons.append("scan.own_records")
        if _SENSITIVE.search(text):
            cls = DataClass.SENSITIVE
            reasons.append("scan.sensitive_term")
        return ScanResult(spans, cls, own, reasons)


def _dedupe(spans: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []
    for s in sorted(spans, key=lambda s: (s[0], -(s[1] - s[0]))):
        if out and s[0] < out[-1][1]:
            continue
        out.append(s)
    return out


# ---------------------------------------------------------------- 2. T0 eligibility

def t0_tool(task: str, req: Request) -> str | None:
    if task == "wellbeing":
        return "template"
    if tools.math_intent(req.text):
        return "math"
    if task == "code_debug" and req.attachments.get("code") and req.attachments.get("tests"):
        return "sandbox"
    if task in ("mcq_check", "short_answer_grading") and req.question_id:
        return "answer_key"
    if task in ("admin_query", "study_plan", "report_comments") and req.student_id and tools.sis_intent(req.text):
        return "sis"
    return None


# ---------------------------------------------------------------- 4. difficulty

_HARD_WORDS = re.compile(r"\b(prove|derive|why|compare|contrast|analy[sz]e|evaluate|justify|critique|"
                         r"design|optimi[sz]e|integrate|differential|recursion|complexity|argue)\b", re.I)
_TASK_PRIOR = {"concept_explain": 0.4, "socratic_hint": 0.45, "essay_feedback": 0.55, "essay_grading": 0.7,
               "short_answer_grading": 0.5, "code_debug": 0.5, "lesson_gen": 0.4, "rubric_gen": 0.4,
               "doc_qa": 0.45, "study_plan": 0.4, "report_comments": 0.35}


def difficulty(task: str, text: str) -> float:
    """Question-only difficulty estimate in [0,1]. Also the difficulty baseline4)."""
    base = _TASK_PRIOR.get(task, 0.3)
    n_words = len(text.split())
    length = min(0.25, n_words / 800)
    hard = min(0.3, 0.1 * len(_HARD_WORDS.findall(text)))
    ops = min(0.1, 0.02 * len(re.findall(r"[=+\-*/^]", text)))
    return round(min(1.0, base + length + hard + ops), 3)


# ---------------------------------------------------------------- the whole step

class Understander:
    def __init__(self, policy: dict[str, Any], roster: Iterable[str] = (), visual: bool = False):
        self.policy = policy
        self.visual = visual
        self.scanner = PIIScanner(roster)
        self.conf_min = policy.get("labels", {}).get("task_conf_min", 0.5)
        self.failsafe = True      # ablation "no fail-safe label rules" sets False

    def __call__(self, req: Request) -> Labels:
        rules: list[str] = []
        sg = safeguarding_signal(req.text)
        if sg:
            rules.append("safeguarding.detected")
        task, conf, rule = classify_task(req, self.visual)
        rules.append(rule)
        if sg:
            task = "wellbeing"
        sp = spec(task) if task != "unknown" else UNKNOWN
        scan = self.scanner.scan(req.text)
        rules += scan.reasons

        # Label safety rules: most-restrictive merge.
        sources = [sp.data_class, scan.data_class] if self.failsafe else [sp.data_class]
        if req.app_data_class is not None:
            sources.append(req.app_data_class)
        d = max(sources)
        if d != sp.data_class:
            rules.append(f"label.merge.{sp.data_class.name}->{d.name}")

        iota = sp.identity_coupled or (scan.identity_coupled and self.failsafe)
        if self.failsafe and not iota and (task == "unknown" or conf < self.conf_min) and scan.spans:
            iota = True
            rules.append("label.failsafe.identity_coupled")

        return Labels(task=task, task_conf=conf, data_class=d, identity_coupled=iota, stakes=sp.stakes,
                      latency=sp.latency, difficulty=difficulty(task, req.text), t0_tool=t0_tool(task, req),
                      pii_spans=scan.spans, safeguarding=sg, rules=rules)
