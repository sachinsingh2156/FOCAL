"""RQ1: what share of an institution's AI workload can lower tiers (T0/T1/T2) serve at the
quality bar?

Two views on the test split:
- capability (replay, no routing): for each request, does any lower-tier answer meet its
  stakes bar (calibrated P(good) ≥ 0.5)? Does the cloud's? Expected share met = mean of the
  best P(good) available at each tier set, by task family and role;
- allocation (simulated steady day, 3 seeds): which tier FOCAL actually served each request
  from, and the expected share served at the bar by lower tiers, against cloud-only on the
  same requests (runs/baselines/test/steady).

    python scripts/rq1_tier_mix.py      → runs/rq1/test.{txt,json}
"""
from __future__ import annotations

import collections
import json
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from focal.sim import load_replay  # noqa: E402

W = Path("data/workload")
LOWER = ("T0", "CACHE", "T1", "T2F", "T2")


def best(o: dict, keys: tuple[str, ...]) -> float | None:
    v = [o[k]["p_good"] for k in keys if o.get(k) and o[k].get("p_good") is not None]
    return max(v) if v else None


def main() -> None:
    split, scen = "test", "steady"
    items = {json.loads(l)["id"]: json.loads(l) for l in open(W / f"{split}.jsonl")}
    rp = load_replay(split)
    lines, out = [f"RQ1, {split} split. 'Met' = calibrated P(answer meets its stakes bar)."], {}

    # Capability: best available answer per tier set (T1 = the 3B device model).
    cap = collections.defaultdict(lambda: collections.defaultdict(list))
    for i, r in rp.items():
        it = items.get(i)
        if it is None or not r["opts"] or it["gt"]["safeguarding"]:
            continue
        o = dict(r["opts"])
        if r.get("t0") and r["t0"].get("p_good") is not None:
            o["T0"] = r["t0"]
        lower = best(o, ("T0", "T1:MID", "T2F", "T2"))
        cloud = best(o, ("T3", "T3R"))
        for key in ("all", f"family:{r['family']}", f"role:{it['role']}"):
            if lower is not None:
                cap[key]["lower"].append(lower)
            if cloud is not None:
                cap[key]["cloud"].append(cloud)
                cap[key]["lower_on_cloud_set"].append(lower if lower is not None else 0.0)
                cap[key]["either"].append(max(cloud, lower or 0.0))
    out["capability"] = {k: {m: {"n": len(v), "met": round(st.mean(v), 3)} for m, v in d.items()} for k, d in cap.items()}
    lines.append("\nCapability (replay): mean best P(good) a tier set can reach, per request")
    lines.append(f"{'group':26s} {'n':>4s} {'lower tiers':>11s} | {'n cloud':>7s} {'lower':>6s} {'cloud':>6s} {'either':>6s}")
    for k in sorted(cap, key=lambda x: (x != "all", x)):
        d = out["capability"][k]
        lines.append(f"{k:26s} {d['lower']['n']:4d} {d['lower']['met']:11.3f} | {d.get('cloud', {}).get('n', 0):7d} "
                     f"{d.get('lower_on_cloud_set', {}).get('met', float('nan')):6.3f} {d.get('cloud', {}).get('met', float('nan')):6.3f} "
                     f"{d.get('either', {}).get('met', float('nan')):6.3f}")

    # Allocation: FOCAL's simulated day vs cloud-only.
    base = Path(f"runs/baselines/{split}/{scen}")
    def load(pol):
        return [json.loads(l) for sf in sorted((base / pol).glob("seed*.jsonl")) for l in open(sf)]
    fr, cr = load("focal"), load("cloud_only")
    tiers = collections.Counter()
    by = collections.defaultdict(lambda: collections.Counter())
    met_lower = collections.defaultdict(list)
    for r in fr:
        if "safeguarding" in r["flags"]:
            continue
        t = r["final"]
        tiers[t] += 1
        for key in ("all", f"family:{r['family']}", f"role:{r['role']}"):
            by[key][t] += 1
            met_lower[key].append((r["p_good"] or 0.0) if t in LOWER else 0.0)
    n = sum(tiers.values())
    out["allocation"] = {"tiers": {k: round(v / n, 3) for k, v in tiers.most_common()},
                         "by": {k: {t: round(c / sum(v.values()), 3) for t, c in v.most_common()} for k, v in by.items()},
                         "met_by_lower_tiers": {k: round(st.mean(v), 3) for k, v in met_lower.items()}}
    lines.append(f"\nAllocation (FOCAL, {split} {scen}, {len(list(base.glob('focal/seed*.jsonl')))} seeds; safeguarding hand-offs excluded)")
    lines.append("   served by: " + ", ".join(f"{k} {v:.1%}" for k, v in out["allocation"]["tiers"].items()))
    lines.append(f"   share of all requests served by a lower tier AND meeting the bar (expected): "
                 f"{out['allocation']['met_by_lower_tiers']['all']:.3f}")
    lines.append(f"{'group':26s} {'lower':>6s} {'cloud':>6s} {'human':>6s} {'met by lower':>12s}")
    for k in sorted(by, key=lambda x: (x != "all", x)):
        v = by[k]
        tot = sum(v.values())
        lines.append(f"{k:26s} {sum(v[t] for t in LOWER) / tot:6.3f} {(v['T3'] + v['T3R']) / tot:6.3f} "
                     f"{v['HUMAN'] / tot:6.3f} {out['allocation']['met_by_lower_tiers'][k]:12.3f}")

    # Quality vs cloud-only on the same requests.
    cmap = {(r["seed"], r["n"]): r for r in cr}
    pairs = [(r, cmap[(r["seed"], r["n"])]) for r in fr if "safeguarding" not in r["flags"] and (r["seed"], r["n"]) in cmap]
    fam = collections.defaultdict(lambda: [[], []])
    for a_, b_ in pairs:
        if a_["p_good"] is None or b_["p_good"] is None:
            continue
        for key in ("all", f"family:{a_['family']}"):
            fam[key][0].append(a_["p_good"])
            fam[key][1].append(b_["p_good"])
    out["vs_cloud_only"] = {k: {"n": len(v[0]), "focal": round(st.mean(v[0]), 3), "cloud_only": round(st.mean(v[1]), 3)}
                            for k, v in fam.items()}
    lines.append("\nP(good), FOCAL vs cloud-only on the same simulated requests")
    for k in sorted(fam, key=lambda x: (x != "all", x)):
        v = out["vs_cloud_only"][k]
        lines.append(f"   {k:24s} n={v['n']:5d}  FOCAL {v['focal']:.3f}  cloud-only {v['cloud_only']:.3f}  "
                     f"Δ {v['focal'] - v['cloud_only']:+.3f}")
    Path("runs/rq1").mkdir(parents=True, exist_ok=True)
    Path(f"runs/rq1/{split}.json").write_text(json.dumps(out, indent=1))
    Path(f"runs/rq1/{split}.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
