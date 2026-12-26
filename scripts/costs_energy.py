"""RQ2 cost, energy and CO₂ under the three cost settings.

Re-prices the simulated days afterwards from each step's recorded busy seconds, hardware
profile and cloud tokens (focal/sim.py), so one simulation serves all three settings:

- cloud $: as billed (token prices are fixed; configs/costs.yaml);
- local $: busy seconds × (amortised hardware + electricity) for the device or edge profile;
- teacher $: teacher minutes × wage;
- energy: local busy seconds × power, plus cloud output tokens × Wh per token;
- CO₂: energy × grid intensity.

It also reports the break-even edge utilisation: the busy share at which answering a
request on the edge costs the same as the cloud, from the paired measured answers of the test
replay (edge busy time vs the same request's cloud bill).

    python scripts/costs_energy.py --run runs/baselines/test/steady   → runs/costs/<name>.{txt,json}
"""
from __future__ import annotations

import argparse
import json
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from focal.cost import SECONDS_PER_YEAR, CostModel  # noqa: E402
from focal.sim import load_replay, load_sim_cfg  # noqa: E402

SETTINGS = ("low", "central", "high")


def price_day(recs: list[dict], cm: CostModel) -> dict:
    cloud = local = teach = e_local = e_cloud = 0.0
    for r in recs:
        cloud += r["cloud_usd"]
        teach += cm.teacher_usd(r["teacher_min"])
        for s in r["steps"]:
            if s.get("hw") and s.get("busy"):
                local += cm.local_usd_per_busy_s(s["hw"]) * s["busy"]
                e_local += cm.energy_j(s["hw"], s["busy"])
            if s["opt"] in ("T3", "T3R") and s.get("tok"):
                e_cloud += cm.cloud_energy_j(s["tok"][1])
    e = e_local + e_cloud
    return {"cloud_usd": cloud, "local_usd": local, "teacher_usd": teach, "total_usd": cloud + local + teach,
            "ai_usd": cloud + local, "energy_kj_local": e_local / 1000, "energy_kj_cloud": e_cloud / 1000,
            "energy_kj": e / 1000, "co2_g": cm.co2_g(e), "n": len(recs)}


def break_even(cm: CostModel, split: str = "test") -> dict:
    """Edge utilisation u* at which edge $/request = cloud $/request (paired by request)."""
    cfg = load_sim_cfg()
    rp = load_replay(split)
    out = {}
    for tier in ("T2F", "T2"):
        for prof in ("edge_gpu", "edge_cpu"):
            speed = cfg["edge"]["profiles"][prof]["speed"]
            h = cm.cfg["hardware"][prof]
            amort_per_s_at_full = cm._v(h["price_usd"]) / (cm._v(h["lifetime_years"]) * SECONDS_PER_YEAR)
            elec_per_s = cm._v(h["power_w"]) / 3.6e6 * cm._v(cm.cfg["electricity_usd_per_kwh"])
            busy, usd = [], []
            for r in rp.values():
                o = r["opts"]
                c = o.get("T3") or o.get("T3R")
                e = o.get(tier)
                if c and e and c.get("usd") and e.get("busy_s"):
                    busy.append(e["busy_s"] / speed)
                    usd.append(c["usd"])
            b, u = st.mean(busy), st.mean(usd)
            # edge $ = b · (A / u_util + elec) = cloud $  →  u_util = A·b / (cloud − elec·b)
            margin = u - elec_per_s * b
            ustar = (amort_per_s_at_full * b / margin) if margin > 0 else None
            out[f"{tier}@{prof}"] = {"n": len(busy), "edge_busy_s": round(b, 2), "cloud_usd": round(u, 5),
                                     "break_even_utilisation": None if ustar is None else round(ustar, 4),
                                     "edge_usd_at_configured_util": round(b * (amort_per_s_at_full / cm._v(h["utilisation"]) + elec_per_s), 5)}
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", type=Path, nargs="+", default=[Path("runs/baselines/test/steady")])
    ap.add_argument("--policies", nargs="*", default=None)
    ap.add_argument("--out", type=Path, default=Path("runs/costs"))
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    models = {s: CostModel(setting=s) for s in SETTINGS}
    for run in a.run:
        res: dict = {}
        for d in sorted(p for p in run.iterdir() if p.is_dir()):
            if a.policies and d.name not in a.policies:
                continue
            seeds = sorted(d.glob("seed*.jsonl"))
            if not seeds:
                continue
            days = [[json.loads(l) for l in open(sf)] for sf in seeds]
            res[d.name] = {}
            for s, cm in models.items():
                per = [price_day(day, cm) for day in days]
                res[d.name][s] = {k: round(st.mean(p[k] for p in per), 4) for k in per[0]}
        name = "_".join(run.parts[-2:])
        lines = [f"{run}: cost, energy and CO₂ per simulated day (mean over seeds), three settings (configs/costs.yaml)",
                 f"{'policy':20s} {'setting':8s} {'cloud$':>7s} {'local$':>7s} {'AI $':>7s} {'teach$':>8s} {'total$':>8s} "
                 f"{'kJ loc':>7s} {'kJ cloud':>8s} {'gCO2e':>7s} {'$/100 AI':>8s}"]
        for pol, by in res.items():
            for s in SETTINGS:
                v = by[s]
                lines.append(f"{pol:20s} {s:8s} {v['cloud_usd']:7.2f} {v['local_usd']:7.2f} {v['ai_usd']:7.2f} "
                             f"{v['teacher_usd']:8.0f} {v['total_usd']:8.0f} {v['energy_kj_local']:7.0f} "
                             f"{v['energy_kj_cloud']:8.0f} {v['co2_g']:7.0f} {100 * v['ai_usd'] / v['n']:8.3f}")
        be = {s: break_even(cm) for s, cm in models.items()}
        lines.append("\nBreak-even edge utilisation (edge $/request = cloud $/request; paired test requests):")
        for s in SETTINGS:
            for k, v in be[s].items():
                lines.append(f"   {s:8s} {k:14s} n={v['n']:4d}  edge busy {v['edge_busy_s']:6.1f} s  cloud ${v['cloud_usd']:.4f}  "
                             f"break-even utilisation {v['break_even_utilisation']}  edge $ at configured utilisation "
                             f"{v['edge_usd_at_configured_util']}")
        (a.out / f"{name}.json").write_text(json.dumps({"run": str(run), "policies": res, "break_even": be}, indent=1))
        (a.out / f"{name}.txt").write_text("\n".join(lines) + "\n")
        print("\n".join(lines))


if __name__ == "__main__":
    main()
