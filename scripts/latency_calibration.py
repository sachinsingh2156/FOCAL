"""Planner latency calibration: predicted vs simulated, INTERACTIVE requests.

    python scripts/latency_calibration.py > runs/sim/latency_calibration.txt

For each simulator run directory (all seeds pooled), compares the planner's predicted
P(done ok), P(first token ok) and P(both ok) for the chosen plan with what the simulator
produced. Brier = mean (pred − outcome)². Bins: [0,0.2), [0.2,0.5), [0.5,0.8), [0.8,0.95),
[0.95,1]; the worst bin is the largest |pred − sim| in P(both) among bins with ≥ 20 requests.
"""
from __future__ import annotations

import json
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from focal.config import load_policy  # noqa: E402

BINS = [(0.0, 0.2), (0.2, 0.5), (0.5, 0.8), (0.8, 0.95), (0.95, 1.01)]
RUNS = [("dev", "steady"), ("test", "steady"), ("test", "burst"), ("test", "burst_edge_cpu_s2_central")]


def calib(pairs):
    if not pairs:
        return None
    pred = st.mean(p for p, _ in pairs)
    sim = st.mean(o for _, o in pairs)
    brier = st.mean((p - o) ** 2 for p, o in pairs)
    worst = None
    for lo, hi in BINS:
        b = [(p, o) for p, o in pairs if lo <= p < hi]
        if len(b) >= 20:
            gap = st.mean(p for p, _ in b) - st.mean(o for _, o in b)
            if worst is None or abs(gap) > abs(worst[0]):
                worst = (gap, len(b), f"[{lo},{min(hi, 1)}{']' if hi > 1 else ')'}")
    return pred, sim, brier, worst


def main() -> None:
    pol = load_policy()
    tgt = pol["latency"]["INTERACTIVE"]
    ttft_max, done_max = float(tgt["ttft_s"]), float(tgt["done_s"])
    print(f"{'run':44s} {'n':>5s} | {'done pred':>9s} {'sim':>5s} {'Brier':>6s} | {'ttft pred':>9s} {'sim':>5s} "
          f"{'Brier':>6s} | {'both pred':>9s} {'sim':>5s} {'Brier':>6s} | worst bin, both (pred-sim, n) | "
          f"SLA   cloud$/day P(good)")
    for split, scen in RUNS:
        for tag, label in (("_nocells_norefresh", "one dist per tier"), ("_norefresh", "cells"),
                           ("", "cells + refresh")):
            d = Path("runs/sim") / split / (scen + tag)
            if not (d / "summary.json").exists():
                continue
            recs = [json.loads(l) for f in sorted(d.glob("seed*.jsonl")) for l in open(f)]
            inter = [r for r in recs if r["latency_class"] == "INTERACTIVE" and r["pred_p_done"] is not None
                     and r.get("pred_p_both") is not None]
            def ok_t(r): return r["ttft_s"] is not None and r["ttft_s"] <= ttft_max
            def ok_d(r): return r["done_s"] is not None and r["done_s"] <= done_max
            cd = calib([(r["pred_p_done"], float(ok_d(r))) for r in inter])
            ct = calib([(r["pred_p_ttft"], float(ok_t(r))) for r in inter])
            cb = calib([(r["pred_p_both"], float(ok_t(r) and ok_d(r))) for r in inter])
            summ = json.loads((d / "summary.json").read_text())["seeds"]
            sla = st.mean(s["latency"]["INTERACTIVE"]["sla_hit"] for s in summ.values())
            usd = st.mean(s["cost"]["cloud_usd"] for s in summ.values())
            pg = st.mean(s["quality"]["p_good_all"] for s in summ.values())
            w = cb[3]
            ws = f"{w[0]:+.2f} n={w[1]} {w[2]}" if w else "-"
            print(f"{split + ' ' + scen + ' (' + label + ')':44s} {len(inter):5d} | {cd[0]:9.3f} {cd[1]:5.3f} {cd[2]:6.3f} | "
                  f"{ct[0]:9.3f} {ct[1]:5.3f} {ct[2]:6.3f} | {cb[0]:9.3f} {cb[1]:5.3f} {cb[2]:6.3f} | {ws:29s} | "
                  f"{sla:.3f} {usd:7.2f}   {pg:.3f}")


if __name__ == "__main__":
    main()
