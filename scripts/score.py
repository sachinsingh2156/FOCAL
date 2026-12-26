"""Compute Q for every measured answer and judge agreement.

Writes runs/quality/<split>.jsonl (one row per model × item) and prints:
- mean Q per model and task kind (judged Q from Q_JUDGE = phi4, plus deterministic overrides), and the share of answers meeting each item's quality bar;
- Cohen's κ between the two judges per rubric item, raw agreement, and unparsed verdicts;
- (with --audit) a hand-audit sheet of ~10% of judged rows, stratified by task and model.
Run: python scripts/score.py --split dev [--audit]
"""
from __future__ import annotations

import argparse
import collections
import json
import random
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal.config import load_policy  # noqa: E402
from focal.quality import (JUDGED_KIND, Q_JUDGE, RUBRICS, exact_score, grading_score, judged_q, kind_of,  # noqa: E402
                           transcription_score, unfilled_slots)
from scripts.judge import JUDGES, answers, context_for, run_name  # noqa: E402

W = Path("data/workload")
BAR = load_policy()["quality_bar"]
STAKES = {0: "LOW", 1: "MEDIUM", 2: "HIGH"}


def kappa(a: list[bool], b: list[bool]) -> float:
    n = len(a)
    if not n:
        return float("nan")
    po = sum(x == y for x, y in zip(a, b)) / n
    pa, pb = sum(a) / n, sum(b) / n
    pe = pa * pb + (1 - pa) * (1 - pb)
    return (po - pe) / (1 - pe) if pe < 1 else 1.0


def stakes_name(v) -> str:
    return v if isinstance(v, str) else STAKES[int(v)]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="dev")
    ap.add_argument("--cloud", default=None)
    ap.add_argument("--audit", action="store_true")
    a = ap.parse_args()
    name = run_name(a.split, a.cloud)
    items = {json.loads(l)["id"]: json.loads(l) for name in ("all", "heldout") if (W / f"{name}.jsonl").exists()
             for l in open(W / f"{name}.jsonl")}
    jv: dict[str, dict[str, dict]] = {}
    for j in JUDGES:
        p = Path("runs/judge") / name / f"{j.replace(':', '_')}.jsonl"
        jv[j] = {json.loads(l)["key"]: json.loads(l) for l in open(p)} if p.exists() else {}

    out, missing = [], 0
    for r in answers(a.split, a.cloud):
        item = items[r["id"]]
        task = item["gt"]["task"]
        kind = kind_of(task)
        if kind == "not_scored" or item.get("unscored"):     # held-out requests with no usable reference
            continue
        rec = {"id": r["id"], "model": r["model"], "tier": r.get("tier"), "task": task, "kind": kind,
               "bucket": item["gt"]["bucket"], "stakes": stakes_name(item["gt"]["stakes"]),
               "latency": item["gt"]["latency"], "ok": r["ok"]}
        text = r["text"] if r["ok"] else ""
        if not text.strip():
            rec["q"] = 0.0
        elif kind == "exact":
            rec["q"] = exact_score(item, text)
        elif kind == "grading":
            rec["q"], rec["grade"] = grading_score(item, text)
        elif kind == "transcription":
            rec["q"] = transcription_score(item, text)
        else:
            key = f"{r['model']}|{r['id']}"
            vs = {j: jv[j].get(key, {}).get("verdicts") for j in JUDGES}
            if any(v is None for v in vs.values()):
                missing += 1
                rec["q"] = None
            else:
                rec["verdicts"] = vs
                rec["q_by_judge"] = {j: judged_q([v], item, text) for j, v in vs.items()}
                rec["q"] = judged_q([vs[Q_JUDGE]], item, text)            # Q uses phi4 only (hand audit)
                rec["q_both"] = judged_q(list(vs.values()), item, text)  # old definition, for comparison
                if JUDGED_KIND[task] == "generation":
                    rec["slots"] = len(unfilled_slots(text))
        if rec["q"] is not None:
            rec["meets_bar"] = rec["q"] >= BAR[rec["stakes"]]
        out.append(rec)

    qdir = Path("runs/quality"); qdir.mkdir(parents=True, exist_ok=True)
    with open(qdir / f"{name}.jsonl", "w") as f:
        for rec in out:
            f.write(json.dumps(rec) + "\n")

    scored = [r for r in out if r["q"] is not None]
    print(f"{name}: {len(out)} answers, {len(scored)} scored, {missing} judged rows still missing a verdict")
    models = sorted({r["model"] for r in scored})
    kinds = ["exact", "grading", "transcription", "judged"]
    print(f"\n{'model':16s} " + " ".join(f"{k:>13s}" for k in kinds) + f" {'all Q':>7s} {'meets bar':>10s}")
    for m in models:
        rs = [r for r in scored if r["model"] == m]
        cells = []
        for k in kinds:
            ks = [r["q"] for r in rs if r["kind"] == k]
            cells.append(f"{st.mean(ks):6.3f} (n{len(ks):3d})" if ks else f"{'-':>13s}")
        print(f"{m:16s} " + " ".join(cells) + f" {st.mean(r['q'] for r in rs):7.3f} {sum(r['meets_bar'] for r in rs) / len(rs):10.3f}")

    print("\nmean Q by task (columns = models):")
    print(f"{'task':22s} " + " ".join(f"{m[:13]:>13s}" for m in models))
    for t in sorted({r["task"] for r in scored}):
        cells = []
        for m in models:
            qs = [r["q"] for r in scored if r["task"] == t and r["model"] == m]
            cells.append(f"{st.mean(qs):13.2f}" if qs else f"{'-':>13s}")
        print(f"{t:22s} " + " ".join(cells))

    # Judge agreement per rubric item.
    both = [r for r in out if r.get("verdicts")]
    if both and len(JUDGES) > 1:
        print(f"\njudge agreement ({JUDGES[0]} vs {JUDGES[1]}, {len(both)} answers):")
        per_item = collections.defaultdict(lambda: ([], []))
        for r in both:
            v0, v1 = r["verdicts"][JUDGES[0]], r["verdicts"][JUDGES[1]]
            for k in v0:
                per_item[f"{JUDGED_KIND[r['task']]}.{k}"][0].append(v0[k])
                per_item[f"{JUDGED_KIND[r['task']]}.{k}"][1].append(v1[k])
        for k, (x, y) in sorted(per_item.items()):
            agree = sum(p == q for p, q in zip(x, y)) / len(x)
            print(f"  {k:24s} n={len(x):4d} agree {agree:.2f} kappa {kappa(x, y):5.2f} | yes rate {sum(x) / len(x):.2f} / {sum(y) / len(y):.2f}")
        allx = [v for x, _ in per_item.values() for v in x]; ally = [v for _, y in per_item.values() for v in y]
        print(f"  {'ALL ITEMS':24s} n={len(allx):4d} agree {sum(p == q for p, q in zip(allx, ally)) / len(allx):.2f} kappa {kappa(allx, ally):5.2f}")
        qd = [abs(r["q_by_judge"][JUDGES[0]] - r["q_by_judge"][JUDGES[1]]) for r in both]
        print(f"  per-answer |ΔQ| between judges: mean {st.mean(qd):.2f}; ≥ 0.5 on {sum(d >= 0.5 for d in qd)} answers")
    unparsed = {j: sum(1 for v in jv[j].values() if v["verdicts"] is None) for j in JUDGES}
    print(f"unparsed judge outputs: {unparsed}")

    if a.audit and both:
        rnd = random.Random(17)
        strata = collections.defaultdict(list)
        for r in both:
            strata[(r["task"], r["model"])].append(r)
        sample = []
        for key in sorted(strata):
            g = strata[key]
            sample += rnd.sample(g, max(1, round(len(g) * 0.10)))
        src = {(r["model"], r["id"]): r for r in answers(a.split, a.cloud)}
        lines = ["# Hand audit sheet", "",
                 f"{len(sample)} judged answers (~10%, stratified by task × model) from `{name}`.", "",
                 "For each answer, fill in every rubric item on the **Human** line with `yes` or `no`, "
                 "using the same questions the judges answered (listed under each answer). The audit is "
                 "blind: which model wrote the answer, and what the judges said, are in "
                 f"`hand_audit_{name}.key.json`. Don't open that file until you've finished.", "",
                 "When done, run `python scripts/audit_agreement.py` (judge–human κ).", ""]
        key = {}
        for n, r in enumerate(sample, 1):
            item = items[r["id"]]
            row = src[(r["model"], r["id"])]
            ctx = context_for(row, item)
            rubric = RUBRICS[JUDGED_KIND[r["task"]]]
            lines += [f"## {n}. {r['id']} ({r['task']})", "", f"**Request:** {item['text']}", ""]
            if ctx:
                lines += ["**Data the assistant was given (from school tools):**", "", "```", ctx, "```", ""]
            lines += [f"**Reference:** `{json.dumps(item['ref'], ensure_ascii=False)}`", "",
                      "**Answer:**", "", "> " + row["text"].replace("\n", "\n> "), "", "**Questions:**"]
            lines += [f"- `{k}`: {q}" for k, q in rubric.items()]
            lines += ["", "- **Human:** " + ", ".join(f"{k}=" for k in rubric), ""]
            key[n] = {"id": r["id"], "model": r["model"], "task": r["task"], "verdicts": r["verdicts"]}
        p = qdir / f"hand_audit_{name}.md"
        p.write_text("\n".join(lines))
        (qdir / f"hand_audit_{name}.key.json").write_text(json.dumps(key, indent=1))
        print(f"wrote {p} ({len(sample)} answers)")


if __name__ == "__main__":
    main()
