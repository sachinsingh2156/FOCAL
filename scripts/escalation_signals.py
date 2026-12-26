"""RQ5: which escalation signals work at each tier boundary?

For each boundary small → large (T1 → T2F, T2F → T2, T2 → T3, and the long jumps T1 → T2 and
T2F → T3), with cs / cl = "the small / large tier's answer meets the stakes bar"
(calibrated P(good) ≥ 0.5, from the replayed measured answers):

- targets: T1 needs-escalation = ¬cs ∧ cl; T2 untrustworthy = ¬cs; T3 large-success = cl;
- signals (each oriented so that higher = escalate):
  - conf: the small model's mean token probability (log-prob confidence; local tiers only);
  - verifier: FOCAL's verifier rejected the answer (tool / answer-key / pedagogy / confidence
    threshold fitted on dev);
  - length: the small answer's output tokens;
  - difficulty (raw): the router's difficulty score from the question alone;
  - difficulty (calibrated): the planner's dev-fitted P(small fails) for the router's task
    family and difficulty (fitted on dev only, so out of sample on test);
  - task_conf: 1 − the router's task-classification confidence;
- AUROC per signal and target, with a 2,000-resample bootstrap 95% CI;
- controls: always-small, always-large, oracle (escalate exactly when ¬cs ∧ cl), headroom =
  oracle − always-large, and random at matched escalation rate;
- operating point: escalate at the verifier's own rejection rate r; expected P(good) of each
  signal's top-r escalation vs random at r.

    python scripts/escalation_signals.py --split test        → runs/escalation/<split>.{txt,json}
"""
from __future__ import annotations

import argparse
import json
import random
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from focal.planner import Estimates  # noqa: E402
from focal.config import load_policy  # noqa: E402
from focal.sim import load_replay  # noqa: E402
from focal.taxonomy import spec  # noqa: E402
from focal.types import Option  # noqa: E402
from focal.understand import Understander  # noqa: E402
from scripts.label_agreement import to_request  # noqa: E402

W = Path("data/workload")
MEASURE = {"T1": "qwen2.5_3b", "T2F": "gemma3_12b", "T2": "qwen3_30b-a3b"}
REPLAY_KEY = {"T1": "T1:MID", "T2F": "T2F", "T2": "T2", "T3": "T3"}
BOUNDARIES = [("T1", "T2F"), ("T2F", "T2"), ("T2", "T3"), ("T1", "T2"), ("T2F", "T3")]


def auroc(scores: list[float], ys: list[int]) -> float | None:
    pos = [s for s, y in zip(scores, ys) if y]
    neg = [s for s, y in zip(scores, ys) if not y]
    if not pos or not neg:
        return None
    order = sorted(range(len(scores)), key=lambda i: scores[i])
    ranks = [0.0] * len(scores)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and scores[order[j + 1]] == scores[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    rp = sum(r for r, y in zip(ranks, ys) if y)
    return (rp - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg))


def boot_auc(scores, ys, rng, n=2000):
    base = auroc(scores, ys)
    if base is None:
        return None, None, None
    idx = list(range(len(ys)))
    vals = []
    for _ in range(n):
        b = rng.choices(idx, k=len(idx))
        v = auroc([scores[i] for i in b], [ys[i] for i in b])
        if v is not None:
            vals.append(v)
    vals.sort()
    return base, vals[int(0.025 * len(vals))], vals[int(0.975 * len(vals)) - 1]


def topr_quality(score, ps, pl, r):
    """Expected P(good) when the top-r share by score escalates (ties broken by index)."""
    n = len(ps)
    k = round(r * n)
    order = sorted(range(n), key=lambda i: -score[i])
    esc = set(order[:k])
    return st.mean(pl[i] if i in esc else ps[i] for i in range(n))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="test")
    ap.add_argument("--bar", type=float, default=0.5, help="P(good) at or above which an answer counts as correct")
    ap.add_argument("--out", type=Path, default=Path("runs/escalation"))
    a = ap.parse_args()
    rng = random.Random(0)

    replay = load_replay(a.split)
    items = {json.loads(l)["id"]: json.loads(l) for l in open(W / f"{a.split}.jsonl")}
    roster = [s["name"] for s in json.loads((W / "roster.json").read_text())]
    und = Understander(load_policy(), roster)
    labels = {i: und(to_request(it)) for i, it in items.items()}
    est = Estimates.load("configs/estimates_dev.json")
    meas = {t: {r["id"]: r for r in map(json.loads, open(f"runs/measure/{a.split}/{m}.jsonl"))}
            for t, m in MEASURE.items()}

    out = {"split": a.split, "bar": a.bar, "boundaries": {}}
    lines = [f"RQ5 escalation signals, {a.split} split (correct = calibrated P(good) ≥ {a.bar}); "
             "AUROC [bootstrap 95% CI], higher signal = escalate", ""]
    for small, large in BOUNDARIES:
        rows = []
        for i, rp in replay.items():
            o = rp["opts"]
            sk, lk = REPLAY_KEY[small], REPLAY_KEY[large]
            lrec = o.get(lk) or (o.get("T3R") if large == "T3" else None)
            srec = o.get(sk)
            if not srec or not lrec or srec.get("p_good") is None or lrec.get("p_good") is None:
                continue
            m = meas[small].get(i)
            if m is None or m.get("confidence") is None:
                continue
            lab = labels[i]
            fam = spec(lab.task).family
            p_small = est.p(Option[small], lab.difficulty, fam, "MID")
            rows.append({"id": i, "ps": srec["p_good"], "pl": lrec["p_good"],
                         "conf": 1 - m["confidence"], "verifier": 0.0 if srec.get("accepted") else 1.0,
                         "length": float(m.get("out_tokens") or 0), "difficulty_raw": lab.difficulty,
                         "difficulty_cal": 1 - p_small, "task_conf": 1 - lab.task_conf, "family": fam})
        n = len(rows)
        cs = [int(r["ps"] >= a.bar) for r in rows]
        cl = [int(r["pl"] >= a.bar) for r in rows]
        targets = {"T1_needs_escalation": [int(not s and l) for s, l in zip(cs, cl)],
                   "T2_untrustworthy": [int(not s) for s in cs],
                   "T3_large_success": cl}
        ps = [r["ps"] for r in rows]
        pl = [r["pl"] for r in rows]
        r_ver = st.mean(r["verifier"] for r in rows)
        always_s, always_l = st.mean(ps), st.mean(pl)
        oracle = st.mean(max(x, y) for x, y in zip(ps, pl))
        b = {"n": n, "pos_rate": {k: round(st.mean(v), 3) for k, v in targets.items()},
             "always_small": round(always_s, 3), "always_large": round(always_l, 3),
             "oracle": round(oracle, 3), "headroom": round(oracle - always_l, 3),
             "verifier_escalation_rate": round(r_ver, 3), "signals": {}}
        lines.append(f"== {small} → {large}: n={n}; correct small {st.mean(cs):.2f}, large {st.mean(cl):.2f}; "
                     f"needs-escalation {b['pos_rate']['T1_needs_escalation']:.2f}")
        lines.append(f"   P(good): always-small {always_s:.3f}, always-large {always_l:.3f}, oracle {oracle:.3f}, "
                     f"headroom (oracle − always-large) {oracle - always_l:+.3f}")
        rand = (1 - r_ver) * always_s + r_ver * always_l
        lines.append(f"   at the verifier's escalation rate r = {r_ver:.2f}: random {rand:.3f}")
        for sig in ("conf", "verifier", "length", "difficulty_raw", "difficulty_cal", "task_conf"):
            sc = [r[sig] for r in rows]
            res = {}
            for t, ys in targets.items():
                v, lo, hi = boot_auc(sc, ys, rng)
                res[t] = None if v is None else [round(v, 3), round(lo, 3), round(hi, 3)]
            # Within-family AUROC (pairs only inside a family): does the signal know more than the task type?
            num = den = 0.0
            for fam_ in {r["family"] for r in rows}:
                ix = [k for k, r in enumerate(rows) if r["family"] == fam_]
                ys = [targets["T2_untrustworthy"][k] for k in ix]
                v = auroc([sc[k] for k in ix], ys)
                if v is not None:
                    w = sum(ys) * (len(ys) - sum(ys))
                    num, den = num + v * w, den + w
            res["T2_within_family"] = round(num / den, 3) if den else None
            # Expected P(good) at the verifier's escalation rate (ties by score order).
            res["p_good_at_r"] = round(topr_quality(sc, ps, pl, r_ver), 3)
            b["signals"][sig] = res
            fmt = lambda x: "  n/a  " if x is None else f"{x[0]:.3f} [{x[1]:.2f},{x[2]:.2f}]"  # noqa: E731
            lines.append(f"   {sig:15s} T1 {fmt(res['T1_needs_escalation'])}  T2 {fmt(res['T2_untrustworthy'])}  "
                         f"T3 {fmt(res['T3_large_success'])}  T2 within-family {res['T2_within_family']}  "
                         f"P(good)@r {res['p_good_at_r']:.3f}")
        b["random_at_r"] = round(rand, 3)
        out["boundaries"][f"{small}->{large}"] = b
        lines.append("")
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / f"{a.split}.json").write_text(json.dumps(out, indent=1))
    (a.out / f"{a.split}.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
