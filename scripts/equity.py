"""RQ3: how much does connectivity hurt quality, and how much of the gap do the cache, offline
packs and deferral close?

Reads the RQ3 runs (scripts/rerun_all.sh: runs/baselines/test/steady_<profile>[_variant]) and,
for students only, per group (home connectivity × device):
- outcome: P(good) (an unserved request meets no bar), served share, SLA hits; and, since
  8 Dec 2026, P(good on time): P(good) counted only when the answer met its latency class's
  deadline (INTERACTIVE 20 s with first text in 2 s, NEAR 30 s, BATCH 4 h), so deferral to a
  later time no longer looks free;
- allocation: cloud share, lower-tier share, cache/pack share, deferred share, median finish time;
- Δ_outcome: P(good) of the best-served group minus the worst (groups with ≥ 20 student
  requests a day); also the OFFLINE − GOOD and NONE − MID gaps;
- gap closed by a mechanism: FOCAL vs FOCAL without it (no cache/packs, no packs, no
  deferral) or with the equity manager's controller (focal_equity; focal_equity_audit1 audits
  every answer), mean and standard deviation over the seeds (each seed is one simulated day).

    python scripts/equity.py           → runs/equity/summary.{txt,json}
"""
from __future__ import annotations

import collections
import json
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from focal.config import load_policy  # noqa: E402
from focal.sim import sla_hit  # noqa: E402

BASE = Path("runs/baselines/test")
PROFILES = ("connected_school", "low_connectivity", "very_low_connectivity")
MIN_N = 20


def day_groups(recs: list[dict], policy: dict) -> dict[str, dict]:
    g = collections.defaultdict(list)
    for r in recs:
        if r["role"] == "student" and "safeguarding" not in r["flags"]:
            g[r["group"]].append(r)
            g["conn:" + r["group"].split("/")[0]].append(r)
            g["dev:" + r["group"].split("/")[1]].append(r)
            g["all"].append(r)
    out = {}
    for k, rs in g.items():
        served = [r for r in rs if r["served"]]
        out[k] = {"n": len(rs), "p_good": st.mean((r["p_good"] or 0.0) for r in rs),
                  "p_good_ontime": st.mean((r["p_good"] or 0.0) if (r["served"] and sla_hit(r, policy)) else 0.0 for r in rs),
                  "served": st.mean(r["served"] for r in rs),
                  "sla": st.mean(sla_hit(r, policy) for r in served) if served else None,
                  "cloud": st.mean(r["final"] in ("T3", "T3R") for r in rs),
                  "cache": st.mean(r["final"] == "CACHE" for r in rs),
                  "deferred": st.mean(r["attempts"] > 1 or r["final"] == "DEFER" for r in rs),
                  "done_p50": st.median([r["done_s"] for r in served if r["done_s"] is not None]) if served else None}
    return out


def gaps(groups: dict[str, dict]) -> dict[str, float | None]:
    cells = {k: v for k, v in groups.items() if "/" in k and v["n"] >= MIN_N}
    pg = {k: v["p_good"] for k, v in cells.items()}
    pt = {k: v["p_good_ontime"] for k, v in cells.items()}
    g = lambda a, b, m="p_good": (groups[a][m] - groups[b][m]) if a in groups and b in groups else None  # noqa: E731
    return {"outcome_range": (max(pg.values()) - min(pg.values())) if pg else None,
            "ontime_range": (max(pt.values()) - min(pt.values())) if pt else None,
            "none_minus_mid_ontime": g("dev:NONE", "dev:MID", "p_good_ontime"),
            "worst_group": min(pg, key=pg.get) if pg else None,
            "offline_minus_good": g("conn:OFFLINE", "conn:GOOD"),
            "intermittent_minus_good": g("conn:INTERMITTENT", "conn:GOOD"),
            "none_minus_mid": g("dev:NONE", "dev:MID"),
            "alloc_cloud_range": (max(v["cloud"] for v in cells.values()) - min(v["cloud"] for v in cells.values())) if cells else None}


def load_variant(d: Path, policy: dict) -> list[dict] | None:
    seeds = sorted(d.glob("seed*.jsonl"))
    if not seeds:
        return None
    return [day_groups([json.loads(l) for l in open(sf)], policy) for sf in seeds]


def ms(xs):
    xs = [x for x in xs if x is not None]
    if not xs:
        return None
    return (round(st.mean(xs), 3), round(st.stdev(xs), 3) if len(xs) > 1 else 0.0)


def main() -> None:
    policy = load_policy()
    out, lines = {}, ["RQ3 equity (test split, steady day, students only; mean ± SD over seeds = simulated days)", ""]
    for prof in PROFILES:
        variants = {}
        for tag, pol in (("", "focal"), ("", "abl_no_cache"), ("", "abl_no_defer"), ("_nopacks", "focal"),
                         ("", "tools_first"), ("", "device_only"), ("", "edge_only"), ("", "cloud_only"), ("", "privacy_gate"),
                         ("_outstress", "focal"), ("_outstress", "abl_no_cache"), ("_outstress", "abl_no_defer"),
                         ("_packs0.25", "focal"), ("_packs1", "focal"), ("", "focal_equity"), ("", "focal_equity_audit1")):
            days = load_variant(BASE / f"steady_{prof}{tag}" / pol, policy)
            if days:
                variants[f"{pol}{tag}"] = days
        if not variants:
            continue
        res = {}
        for name, days in variants.items():
            gs = [gaps(d) for d in days]
            keys = sorted({k for d in days for k in d})
            res[name] = {"days": len(days),
                         "gaps": {k: ms([g[k] for g in gs]) for k in gs[0] if k != "worst_group"},
                         "worst_group": collections.Counter(g["worst_group"] for g in gs).most_common(1)[0][0],
                         "groups": {k: {m: ms([d[k][m] for d in days if k in d]) for m in days[0].get("all", {})}
                                    for k in keys}}
        out[prof] = res
        lines.append(f"== {prof}")
        lines.append(f"   {'variant':26s} {'days':>4s} {'P(good) all':>14s} {'range (best−worst)':>19s} {'OFFLINE−GOOD':>14s} "
                     f"{'INTERM−GOOD':>13s} {'NONE−MID':>13s} {'cloud range':>12s} {'on time: all':>14s} {'range':>14s} {'NONE−MID':>14s}  worst group")
        f = lambda t: "      —      " if t is None else f"{t[0]:+.3f}±{t[1]:.3f}"  # noqa: E731
        for name, v in res.items():
            pg = v["groups"]["all"]["p_good"]
            g = v["gaps"]
            lines.append(f"   {name:26s} {v['days']:4d} {pg[0]:8.3f}±{pg[1]:.3f} {f(g['outcome_range']):>19s} "
                         f"{f(g['offline_minus_good']):>14s} {f(g['intermittent_minus_good']):>13s} {f(g['none_minus_mid']):>13s} "
                         f"{f(g['alloc_cloud_range']):>12s} {v['groups']['all']['p_good_ontime'][0]:8.3f}±{v['groups']['all']['p_good_ontime'][1]:.3f} "
                         f"{f(g['ontime_range']):>14s} {f(g['none_minus_mid_ontime']):>14s}  {v['worst_group']}")
        if "focal" in res:
            lines.append("   FOCAL by group (P(good), served, cloud share, cache/pack share, deferred, median finish s):")
            for k, v in res["focal"]["groups"].items():
                if "/" in k or k.startswith(("conn:", "dev:")):
                    gv = lambda m: v[m][0] if v.get(m) else float("nan")  # noqa: E731
                    lines.append(f"      {k:24s} n/day {gv('n'):6.1f}  P(good) {gv('p_good'):.3f}  served {gv('served'):.3f}  "
                                 f"cloud {gv('cloud'):.3f}  cache {gv('cache'):.3f}  deferred {gv('deferred'):.3f}  "
                                 f"finish p50 {gv('done_p50'):.1f}")
        lines.append("")
    Path("runs/equity").mkdir(parents=True, exist_ok=True)
    Path("runs/equity/summary.json").write_text(json.dumps(out, indent=1))
    Path("runs/equity/summary.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
