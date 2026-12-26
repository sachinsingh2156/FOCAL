"""T0: deterministic tools.

Tools are answerers *and* verifiers. Nothing here calls a model.
"""
from __future__ import annotations

import ast
import operator
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Any

import sympy as sp
from sympy.parsing.sympy_parser import (convert_xor, implicit_multiplication_application,
                                        parse_expr, standard_transformations)

# ---------------------------------------------------------------- safe arithmetic

_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
        ast.Pow: operator.pow}
_UN = {ast.UAdd: operator.pos, ast.USub: operator.neg}


class ToolError(ValueError):
    pass


def safe_arith(expr: str) -> float:
    """Evaluate +-*/ // % ** on numbers only. No names, calls or attributes."""
    expr = expr.replace("^", "**").replace("×", "*").replace("÷", "/")
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        raise ToolError(f"not arithmetic: {expr!r}") from e

    def ev(n: ast.AST) -> float:
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _BIN:
            a, b = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Pow) and (abs(b) > 100 or abs(a) > 1e6):
                raise ToolError("exponent too large")
            return _BIN[type(n.op)](a, b)
        if isinstance(n, ast.UnaryOp) and type(n.op) in _UN:
            return _UN[type(n.op)](ev(n.operand))
        raise ToolError(f"unsupported syntax: {type(n).__name__}")

    try:
        return ev(tree)
    except ZeroDivisionError as e:
        raise ToolError("division by zero") from e


def fmt_num(x: float) -> str:
    if isinstance(x, float) and x.is_integer():
        return str(int(x))
    if isinstance(x, float):
        return f"{x:.6g}"
    return str(x)


# ---------------------------------------------------------------- symbolic maths

_ALLOWED_MATH = re.compile(r"^[0-9a-zA-Z+\-*/^().=,\s]+$")
_FUNCS = {"sin", "cos", "tan", "log", "ln", "exp", "sqrt", "pi", "e", "abs"}
_TRANSFORMS = standard_transformations + (implicit_multiplication_application, convert_xor)
_MAX_LEN = 200


def _check_math_text(s: str) -> None:
    if len(s) > _MAX_LEN or not _ALLOWED_MATH.match(s):
        raise ToolError("not a supported maths expression")
    for word in re.findall(r"[a-zA-Z]{2,}", s):
        if word.lower() not in _FUNCS:
            raise ToolError(f"unknown name {word!r}")
    if re.search(r"\*\*\s*\d{3,}|\^\s*\d{3,}", s):
        raise ToolError("exponent too large")


def parse_math(s: str) -> sp.Expr:
    s = s.strip().replace("ln", "log")
    _check_math_text(s)
    try:
        return parse_expr(s, transformations=_TRANSFORMS, evaluate=True)
    except Exception as e:  # sympy raises many types
        raise ToolError(f"cannot parse {s!r}") from e


def solve_equation(eq_text: str) -> list[str]:
    if eq_text.count("=") != 1:
        raise ToolError("need exactly one '='")
    lhs, rhs = eq_text.split("=")
    expr = parse_math(lhs) - parse_math(rhs)
    syms = sorted(expr.free_symbols, key=lambda v: v.name)
    if len(syms) != 1:
        raise ToolError("need exactly one unknown")
    sols = sp.solve(sp.Eq(expr, 0), syms[0])
    return [f"{syms[0]} = {sp.nsimplify(s)}" for s in sols]


def check_solution(eq_text: str, var_value: str) -> bool:
    """Is `x = 3` a solution of `2x + 1 = 7`?"""
    lhs, rhs = eq_text.split("=")
    var, val = [p.strip() for p in var_value.split("=")]
    expr = parse_math(lhs) - parse_math(rhs)
    v = sp.Symbol(var)
    return sp.simplify(expr.subs(v, parse_math(val))) == 0


def symbolic_op(op: str, expr_text: str) -> str:
    e = parse_math(expr_text)
    syms = sorted(e.free_symbols, key=lambda v: v.name)
    if op == "simplify":
        r = sp.simplify(e)
    elif op == "expand":
        r = sp.expand(e)
    elif op == "factor":
        r = sp.factor(e)
    elif op in ("differentiate", "derivative"):
        if not syms:
            raise ToolError("nothing to differentiate")
        r = sp.diff(e, syms[0])
    elif op == "integrate":
        if not syms:
            raise ToolError("nothing to integrate")
        r = sp.integrate(e, syms[0])
    else:
        raise ToolError(f"unknown op {op}")
    return str(r).replace("**", "^")


def equivalent(a: str, b: str) -> bool:
    """Numeric/algebraic equivalence check used by verifiers and the cache key guard."""
    try:
        return sp.simplify(parse_math(a) - parse_math(b)) == 0
    except ToolError:
        return a.strip().lower() == b.strip().lower()


# ---------------------------------------------------------------- maths intent parsing

_LEAD = re.compile(r"^(please\s+)?(what\s+is|what's|calculate|compute|evaluate|find|work\s+out|"
                   r"how\s+much\s+is)\s+", re.I)
_OPS = re.compile(r"\b(solve|simplify|expand|factor|factorise|factorize|differentiate|derivative of|integrate)\b", re.I)
_CHECK = re.compile(r"is\s+([a-z]\s*=\s*[-\d./]+)\s+(?:a\s+|the\s+)?(?:correct\s+)?(?:solution|answer|right|correct)"
                    r"(?:\s+(?:to|for|of))?\s*:?\s*(.+?)\??$", re.I)


@dataclass
class MathIntent:
    kind: str            # arith | solve | op | check
    payload: str
    op: str = ""
    extra: str = ""


def math_intent(text: str) -> MathIntent | None:
    """Return a MathIntent only if a tool can answer the request *exactly*."""
    t = text.strip().rstrip("?.! ").strip()
    m = _CHECK.search(t)
    if m:
        eq = m.group(2).strip()
        if "=" in eq:
            try:
                _check_math_text(eq)
                return MathIntent("check", eq, extra=m.group(1))
            except ToolError:
                return None
    m = _OPS.search(t)
    if m:
        op = m.group(1).lower()
        op = {"factorise": "factor", "factorize": "factor", "derivative of": "differentiate"}.get(op, op)
        rest = t[m.end():].strip(" :")
        rest = re.sub(r"^(for\s+[a-z]\s*:?\s*|the\s+equation\s+|the\s+expression\s+)", "", rest, flags=re.I)
        rest = re.sub(r"\s+(for|with respect to|wrt)\s+[a-z]$", "", rest, flags=re.I)
        try:
            _check_math_text(rest)
        except ToolError:
            return None
        if op == "solve":
            return MathIntent("solve", rest) if rest.count("=") == 1 else None
        return MathIntent("op", rest, op=op)
    stripped = _LEAD.sub("", t)
    if re.fullmatch(r"[\d\s+\-*/^().×÷%]+", stripped) and re.search(r"\d", stripped) and re.search(r"[+\-*/^×÷%]", stripped):
        return MathIntent("arith", stripped)
    return None


def run_math(mi: MathIntent) -> str:
    if mi.kind == "arith":
        return fmt_num(safe_arith(mi.payload))
    if mi.kind == "solve":
        sols = solve_equation(mi.payload)
        return "; ".join(sols) if sols else "no solution"
    if mi.kind == "op":
        return symbolic_op(mi.op, mi.payload)
    if mi.kind == "check":
        ok = check_solution(mi.payload, mi.extra)
        return f"{'Yes' if ok else 'No'}: {mi.extra} {'is' if ok else 'is not'} a solution of {mi.payload}."
    raise ToolError(mi.kind)


# ---------------------------------------------------------------- code sandbox

def run_code(code: str, tests: str, timeout_s: float = 5.0) -> dict[str, Any]:
    """Run synthetic student code + tests in a separate isolated interpreter.

    Isolation is limited (separate process, -I, empty temp dir, CPU time limit). It is meant
    for the synthetic workload only, not for untrusted real-world code.
    """
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "prog.py")
        with open(path, "w") as f:
            f.write(code + "\n\n" + tests + "\n")

        def limits() -> None:  # pragma: no cover - runs in the child
            import resource
            resource.setrlimit(resource.RLIMIT_CPU, (int(timeout_s), int(timeout_s) + 1))

        t = time.perf_counter()
        try:
            p = subprocess.run([sys.executable, "-I", path], cwd=d, capture_output=True, text=True,
                               timeout=timeout_s, preexec_fn=limits, env={"PATH": "/usr/bin:/bin"})
            out = {"passed": p.returncode == 0, "stdout": p.stdout[-2000:], "stderr": p.stderr[-2000:]}
        except subprocess.TimeoutExpired:
            out = {"passed": False, "stdout": "", "stderr": "timeout"}
        out["ms"] = (time.perf_counter() - t) * 1000
        return out


# ---------------------------------------------------------------- answer key

class AnswerKey:
    def __init__(self, answers: dict[str, str] | None = None):
        self.answers = dict(answers or {})

    def check(self, question_id: str, answer: str) -> bool | None:
        ref = self.answers.get(question_id)
        if ref is None:
            return None
        return equivalent(ref, answer) if re.search(r"\d", ref) else ref.strip().lower() == answer.strip().lower()

    def get(self, question_id: str) -> str | None:
        return self.answers.get(question_id)


# ---------------------------------------------------------------- mock SIS (synthetic data)

class MockSIS:
    """A tiny synthetic student information system in SQLite (in memory)."""

    def __init__(self, students: list[dict[str, Any]] | None = None):
        self.db = sqlite3.connect(":memory:", check_same_thread=False)   # dashboard threads (serialised)
        c = self.db.cursor()
        c.executescript("""
            CREATE TABLE students(id TEXT PRIMARY KEY, name TEXT, grade TEXT, section TEXT);
            CREATE TABLE fees(student_id TEXT, due REAL, due_date TEXT);
            CREATE TABLE attendance(student_id TEXT, present INTEGER, total INTEGER);
            CREATE TABLE marks(student_id TEXT, subject TEXT, score REAL);
            CREATE TABLE timetable(section TEXT, day TEXT, period INTEGER, subject TEXT);
        """)
        for s in students or []:
            c.execute("INSERT INTO students VALUES(?,?,?,?)", (s["id"], s["name"], s["grade"], s["section"]))
            c.execute("INSERT INTO fees VALUES(?,?,?)", (s["id"], s.get("fee_due", 0.0), s.get("due_date", "2027-01-15")))
            c.execute("INSERT INTO attendance VALUES(?,?,?)", (s["id"], s.get("present", 90), s.get("total", 100)))
            for subj, score in s.get("marks", {}).items():
                c.execute("INSERT INTO marks VALUES(?,?,?)", (s["id"], subj, score))
        days = ["monday", "tuesday", "wednesday", "thursday", "friday"]
        subjects = ["maths", "science", "english", "programming", "history", "art"]
        for sec in {s["section"] for s in students or []}:
            for di, day in enumerate(days):
                for p in range(1, 6):
                    c.execute("INSERT INTO timetable VALUES(?,?,?,?)", (sec, day, p, subjects[(di + p) % len(subjects)]))
        self.db.commit()

    def names(self) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT name FROM students")]

    def student(self, sid: str) -> dict[str, Any] | None:
        r = self.db.execute("SELECT id,name,grade,section FROM students WHERE id=?", (sid,)).fetchone()
        return dict(zip(("id", "name", "grade", "section"), r)) if r else None

    def answer(self, intent: str, sid: str, day: str | None = None) -> str:
        st = self.student(sid)
        if st is None:
            raise ToolError("unknown student")
        if intent == "fee":
            due, date = self.db.execute("SELECT due,due_date FROM fees WHERE student_id=?", (sid,)).fetchone()
            return f"Fee due: {due:.2f} by {date}." if due > 0 else "No fees are due."
        if intent == "attendance":
            p, t = self.db.execute("SELECT present,total FROM attendance WHERE student_id=?", (sid,)).fetchone()
            return f"Attendance: {p}/{t} days ({100 * p / t:.1f}%)."
        if intent == "timetable":
            day = day or "monday"
            rows = self.db.execute("SELECT period,subject FROM timetable WHERE section=? AND day=? ORDER BY period",
                                   (st["section"], day)).fetchall()
            return f"{day.capitalize()}: " + ", ".join(f"P{p} {s}" for p, s in rows)
        if intent == "marks":
            rows = self.db.execute("SELECT subject,score FROM marks WHERE student_id=?", (sid,)).fetchall()
            return "Marks: " + ", ".join(f"{s} {v:g}" for s, v in rows)
        raise ToolError(f"unknown SIS intent {intent}")


_SIS_INTENTS = [("fee", re.compile(r"\bfees?\b|\bdues?\b|\bpay(ment)?\b", re.I)),
                ("attendance", re.compile(r"\battendance\b|\bdays\s+(present|absent)\b", re.I)),
                ("timetable", re.compile(r"\btime\s?table\b|\bschedule\b|\bwhat\s+(class|period)", re.I)),
                ("marks", re.compile(r"\bmarks?\b|\bgrades?\b|\bscores?\b", re.I))]
_DAY = re.compile(r"\b(monday|tuesday|wednesday|thursday|friday)\b", re.I)


def sis_intent(text: str) -> tuple[str, str | None] | None:
    for name, rx in _SIS_INTENTS:
        if rx.search(text):
            d = _DAY.search(text)
            return name, (d.group(1).lower() if d else None)
    return None


# ---------------------------------------------------------------- templates

SAFEGUARDING_REPLY = (
    "Thank you for telling me. What you are feeling matters, and you do not have to deal with "
    "it alone. I have let a member of staff who can help know, and they will contact you soon. "
    "If you are in danger right now, please speak to a trusted adult or call your local "
    "emergency or helpline number{helpline}."
)

# For an app without a staff console: nobody is told, so the reply must not say that somebody is.
SAFEGUARDING_REPLY_NO_STAFF = (
    "Thank you for telling me. What you are feeling matters, and you do not have to deal with "
    "it alone. This chat cannot tell anyone at your school, so please talk today to an adult you "
    "trust, such as a teacher or a school counsellor. If you are in danger right now, please call "
    "your local emergency or helpline number{helpline}."
)

# For the chat app: used only after the alert has really been stored for the staff page.
SAFEGUARDING_REPLY_ALERT = (
    "Thank you for telling me. What you are feeling matters, and you do not have to deal with "
    "it alone. An alert with your message has been sent to the school's support staff, and they "
    "can reply to you here. They may not know who you are, so please also tell an adult you trust. "
    "If you are in danger right now, please speak to a trusted adult or call your local "
    "emergency or helpline number{helpline}."
)
SAFEGUARDING_REPLIES = {"told": SAFEGUARDING_REPLY, "alert": SAFEGUARDING_REPLY_ALERT, "none": SAFEGUARDING_REPLY_NO_STAFF}


def safeguarding_reply(helpline: str | None = None, staff: str = "told") -> str:
    return SAFEGUARDING_REPLIES[staff].format(helpline=f" ({helpline})" if helpline else "")
