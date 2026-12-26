"""Labelled rows for fitting the planner's estimates.

One row per (local model, request that reaches a model tier), with:
- what the planner sees online: tier, device profile (T1), router family, difficulty;
- what the verifier decides: its path (confidence / tool / pedagogy / ...), the log-prob
  confidence, and whether it accepts at the current thresholds;
- the outcome: `p_good`, the probability that a human would judge the answer good enough
  (Q ≥ the stakes bar), and `q_cal`, the expected human Q.

Requests that T0 answers outright (exact tasks with a tool answer) never reach a model, so
they are left out. Not-scored tasks (wellbeing, IEP notes) are left out too.

Human calibration: each phi4 rubric verdict, after the
deterministic overrides (hint leak, unfilled slots), is replaced by P(human yes | phi4
verdict, rubric item), estimated on the hand-audited answers to dev items only (both audits;
since the 8 Dec re-split, audit answers to test items are held out) and smoothed toward the
answer type and then all items. Items are treated as independent, so the human Q of an
answer has an exact distribution and P(Q ≥ bar) is computed from it. Exact, grading and
transcription Q are computed from ground truth and need no calibration.
"""
from __future__ import annotations

import collections
import itertools
import json
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal.config import load_policy  # noqa: E402
from focal.orchestrator import CONTEXT_TASKS  # noqa: E402
from focal.quality import JUDGED_KIND, hint_leaks, unfilled_slots  # noqa: E402
from focal.types import Option, TierResult  # noqa: E402

W = Path("data/workload")
BAR = load_policy()["quality_bar"]
PROFILE = {"qwen2.5:1.5b": "LOW", "qwen2.5:3b": "MID"}
OPTION = {"qwen2.5:1.5b": Option.T1, "qwen2.5:3b": Option.T1, "gemma3:12b": Option.T2F, "qwen3:30b-a3b": Option.T2}


def tier_key(model: str) -> str:
    """T1 is split by device profile because LOW and MID run different models."""
    o = OPTION[model]
    return f"T1:{PROFILE[model]}" if o == Option.T1 else o.value


def phi4_after_overrides(task: str, item: dict, text: str, verdicts: dict[str, bool]) -> dict[str, bool]:
    v = dict(verdicts)
    if task == "socratic_hint" and "no_leak" in v and hint_leaks(item, text):
        v["no_leak"] = False
    if JUDGED_KIND.get(task) == "generation" and "usable" in v and unfilled_slots(text):
        v["usable"] = False
    return v


def human_calibration(pseudo: float = 4.0, fit_split: str | None = "dev") -> tuple[Callable[[str, str, bool], float], dict[str, Any]]:
    """P(human yes | phi4 verdict, kind, item), fitted on audited answers to `fit_split` items
    (None: every audited answer, the pre-8-Dec behaviour that leaked test into the fit)."""
    from openpyxl import load_workbook  # noqa: F401  (needed by from_xlsx)
    from scripts.audit_agreement import human_labels
    from scripts.judge import answers
    items = {json.loads(l)["id"]: json.loads(l) for l in open(W / "all.jsonl")}
    c: dict[tuple, list[float]] = collections.defaultdict(lambda: [0.0, 0.0])
    n_ans = n_marks = 0
    fit_ids = {json.loads(l)["id"] for l in open(W / f"{fit_split}.jsonl")} if fit_split else None
    texts = {(r["model"], r["id"]): r["text"] for s in ("dev", "test") for r in answers(s, None)}
    for audit in ("dev", "test"):   # audit files keep the names of the split they were drawn from
        key = json.loads(Path(f"runs/quality/hand_audit_{audit}.key.json").read_text())
        human = human_labels(audit, key)
        for n, h in human.items():
            rec = key[n]
            if (fit_ids is not None and rec["id"] not in fit_ids) or (rec["model"], rec["id"]) not in texts:
                continue
            kind = JUDGED_KIND[rec["task"]]
            pv = phi4_after_overrides(rec["task"], items[rec["id"]], texts[(rec["model"], rec["id"])],
                                      rec["verdicts"]["phi4"])
            n_ans += 1
            for it, hv in h.items():
                n_marks += 1
                for k in ((kind, it, pv[it]), (kind, None, pv[it]), (None, None, pv[it])):
                    c[k][0] += hv
                    c[k][1] += 1

    def p(kind: str, item: str, verdict: bool) -> float:
        g = c[(None, None, verdict)]
        base = (g[0] + 1) / (g[1] + 2)
        k = c[(kind, None, verdict)]
        pk = (k[0] + pseudo * base) / (k[1] + pseudo)
        i = c[(kind, item, verdict)]
        return (i[0] + pseudo * pk) / (i[1] + pseudo)

    table = {f"{k[0] or '*'}.{k[1] or '*'}|phi4={'yes' if k[2] else 'no'}": {"n": int(v[1]), "p_human_yes": round(p(k[0] or "", k[1] or "", k[2]), 3)}
             for k, v in sorted(c.items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1]), kv[0][2]))}
    return p, {"answers": n_ans, "marks": n_marks, "pseudo_count": pseudo, "fit_split": fit_split, "table": table}


def p_at_least(probs: list[float], bar: float) -> float:
    """P(mean of independent Bernoulli(probs) ≥ bar), exactly (≤ 4 items)."""
    n = len(probs)
    tot = 0.0
    for bits in itertools.product((0, 1), repeat=n):
        if sum(bits) / n >= bar - 1e-9:
            pr = 1.0
            for b, p in zip(bits, probs):
                pr *= p if b else 1 - p
            tot += pr
    return tot


def build_rows(split: str, cal: Callable[[str, str, bool], float]) -> list[dict[str, Any]]:
    from focal.system import build
    from scripts.label_agreement import to_request
    items = {json.loads(l)["id"]: json.loads(l) for l in open(W / "all.jsonl")}
    quality = {(r["model"], r["id"]): r for r in map(json.loads, open(f"runs/quality/{split}.jsonl"))}
    f = build(json.loads((W / "roster.json").read_text()), json.loads((W / "answer_key.json").read_text()),
              run_dir=Path("runs/fit/_tmp"), use_cache=False, estimates_path=None)   # default thresholds
    labels_cache: dict[str, Any] = {}
    rows = []
    for path in sorted(Path(f"runs/measure/{split}").glob("*.jsonl")):
        for m in map(json.loads, open(path)):
            item = items[m["id"]]
            t0_short = (m["t0_answer"] is not None and m["family"] == "exact" and not m["hint_mode"]
                        and m["router_task"] not in CONTEXT_TASKS)
            qrow = quality.get((m["model"], m["id"]))
            if t0_short or qrow is None or qrow.get("q") is None:
                continue
            if m["id"] not in labels_cache:
                req = to_request(item)
                labels_cache[m["id"]] = (req, f.understander(req))
            req, lab = labels_cache[m["id"]]
            bar = BAR[qrow["stakes"]]
            text = m["text"] if m["ok"] else ""
            if qrow["kind"] == "judged" and qrow.get("verdicts") and text.strip():
                kind = JUDGED_KIND[qrow["task"]]
                pv = phi4_after_overrides(qrow["task"], item, text, qrow["verdicts"]["phi4"])
                probs = [cal(kind, it, v) for it, v in pv.items()]
                p_good, q_cal = p_at_least(probs, bar), sum(probs) / len(probs)
            else:
                p_good, q_cal = float(qrow["q"] >= bar), qrow["q"]
            res = TierResult(OPTION[m["model"]], text, ok=bool(m["ok"]), confidence=m["confidence"])
            v = f.verifier(res, lab, req, m["family"], m["hint_mode"], m["reference_from_t0"])
            rows.append({"id": m["id"], "model": m["model"], "tier": tier_key(m["model"]), "option": OPTION[m["model"]].value,
                         "family": m["family"], "task": qrow["task"], "kind": qrow["kind"], "stakes": qrow["stakes"],
                         "difficulty": lab.difficulty, "bucket": qrow["bucket"], "confidence": m["confidence"],
                         "verifier": v.verifier, "accepted": v.accept, "q_raw": qrow["q"], "q_cal": q_cal,
                         "p_good": p_good, "ttft_ms": m.get("ttft_ms"), "total_ms": m.get("total_ms")})
    return rows
