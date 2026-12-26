"""Run the discrete-event simulator (focal/sim.py).

    python scripts/build_replay.py            # once, after measurements change
    python scripts/simulate.py --split test --scenario steady burst --seeds 0 1 2

Writes runs/sim/<split>/<scenario>/seed<k>.jsonl (one record per request) and summary.json.
The planner is FOCAL's own, with the dev-fitted estimates, configured for the simulated
deployment (focal/sim.configure_planner): T1 latency from the dev replay at the device speeds,
and the edge's slots and speed.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from focal.sim import (Simulator, configure_planner, gt_allowed_options, load_replay, load_sim_cfg,  # noqa: E402
                       make_jobs, make_users, summarise, egress_scrub, noisy_labels)
from focal.planner import LatencyDrift  # noqa: E402
from focal.system import build  # noqa: E402
from scripts.label_agreement import to_request  # noqa: E402

W = Path("data/workload")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="dev")
    ap.add_argument("--scenario", nargs="+", default=["steady"])
    ap.add_argument("--seeds", nargs="+", type=int, default=[0])
    ap.add_argument("--speed", default="central", choices=["low", "central", "high"])
    ap.add_argument("--edge", default="edge_gpu")
    ap.add_argument("--slots", type=int, default=None, help="edge slots (default: configs/sim.yaml)")
    ap.add_argument("--no_lat_cells", action="store_true", help="ablation: one latency distribution per tier")
    ap.add_argument("--no_lat_refresh", action="store_true", help="ablation: no online latency refresh")
    ap.add_argument("--cloud_slow", type=float, default=1.0, help="stress: the cloud is this many times slower than measured (planner not told)")
    ap.add_argument("--population", default=None, help="population profile from configs/sim.yaml (RQ3)")
    ap.add_argument("--outages", default=None, choices=[None, "stress"], help="INTERMITTENT outage model: stress = the old harsh placeholder")
    ap.add_argument("--no_cache", action="store_true", help="ablation: no semantic cache or offline packs")
    ap.add_argument("--no_packs", action="store_true", help="ablation: cache but no offline packs")
    ap.add_argument("--pack_coverage", type=float, default=None)
    ap.add_argument("--faults", default=None, help="fault scenario from configs/sim.yaml fault_scenarios (RQ2)")
    ap.add_argument("--label_noise", type=float, default=0.0, help="RQ2: probability a non-PUBLIC request is mislabelled less restrictive")
    ap.add_argument("--mc", type=int, default=100, help="planner Monte Carlo samples per plan")
    ap.add_argument("--out", type=Path, default=Path("runs/sim"))
    a = ap.parse_args()

    cfg = load_sim_cfg()
    if a.slots:
        cfg["edge"]["slots"] = a.slots
    tag = "" if (a.edge == "edge_gpu" and not a.slots and a.speed == "central") else \
        f"_{a.edge}_s{cfg['edge']['slots']}_{a.speed}"
    tag += f"_cloudx{a.cloud_slow:g}" if a.cloud_slow != 1.0 else ""
    cfg["cloud_slow"] = a.cloud_slow
    tag += "_nocells" if a.no_lat_cells else ""
    tag += "_norefresh" if a.no_lat_refresh else ""
    if a.population:
        cfg["population"].update(cfg["population"]["profiles"][a.population])
        tag += f"_{a.population}"
    if a.outages == "stress":
        cfg["network"]["intermittent"] = cfg["network"]["intermittent_stress"]
        tag += "_outstress"
    if a.no_cache:
        cfg["cache"]["enabled"] = False
        tag += "_nocache"
    elif a.no_packs:
        cfg["cache"]["packs"]["enabled"] = False
        tag += "_nopacks"
    elif a.pack_coverage is not None:
        cfg["cache"]["packs"]["coverage"] = a.pack_coverage
        tag += f"_packs{a.pack_coverage:g}"
    if a.faults:
        cfg.setdefault("faults", {})["events"] = cfg["fault_scenarios"][a.faults]
        tag += f"_{a.faults}"
    tag += f"_noise{a.label_noise:g}" if a.label_noise else ""
    roster = json.loads((W / "roster.json").read_text())
    ak = json.loads((W / "answer_key.json").read_text())
    f = build(roster, ak, run_dir=Path("runs/sim/_tmp"), use_cache=False)
    configure_planner(f.planner, cfg, a.speed, a.edge)
    if a.no_lat_cells:
        f.planner.est.lat_cells = {}
        f.planner.est.lat_samples = {}
    t1_lat = {k: v for k, v in f.planner.est.lat.items() if k.startswith("T1")}
    f.planner.n = a.mc
    print(f"planner latency estimates: {dict(f.planner.est.lat)}; edge slots {f.planner.est.edge_slots}")

    items = [json.loads(l) for l in open(W / f"{a.split}.jsonl")]
    replay = load_replay(a.split)
    reqs = {it["id"]: to_request(it) for it in items}
    labels = {it["id"]: f.understander(reqs[it["id"]]) for it in items}
    gt = {it["id"]: gt_allowed_options(it, reqs[it["id"]], f.policy) for it in items}
    scrub0 = egress_scrub(items, f, labels)

    for scen in a.scenario:
        d = a.out / a.split / (scen + tag)
        d.mkdir(parents=True, exist_ok=True)
        for old in d.glob("seed*.jsonl"):      # readers glob every seed file: drop days from an earlier run
            if old.stem[4:] not in {str(s) for s in a.seeds}:
                old.unlink()
        summaries = {}
        for seed in a.seeds:
            rng = random.Random(seed)
            users = make_users(cfg, rng, float(cfg["horizon_s"]))
            lab_s = noisy_labels(labels, a.label_noise, random.Random(1000 + seed)) if a.label_noise else labels
            scrub = egress_scrub(items, f, lab_s) if a.label_noise else scrub0
            jobs = make_jobs(items, replay, lab_s, reqs, gt, users, cfg, scen, rng)
            for j in jobs:
                j.scrub = scrub[j.item["id"]]
            f.planner.rng = random.Random(seed)
            f.planner.est.drift = None if a.no_lat_refresh else LatencyDrift()     # each day starts from the dev cells
            sim = Simulator(f.policy, f.planner, cfg, seed=seed, speed=a.speed, edge_profile=a.edge)
            recs = sim.run(jobs)
            assert len(recs) == len(jobs), (len(recs), len(jobs))
            with open(d / f"seed{seed}.jsonl", "w") as fh:
                for r in recs:
                    fh.write(json.dumps(r) + "\n")
            summaries[seed] = summarise(recs, f.policy)
            s = summaries[seed]
            print(f"\n== {a.split} {scen} seed {seed}: {s['n']} requests, served {s['served']}, "
                  f"final {s['final']}")
            for cls, v in s["latency"].items():
                print(f"   {cls:11s} n={v['n']:4d} SLA hit {v['sla_hit']:.3f} (planner predicted done-ok {v['pred_p_done']}"
                      f"{', ttft-ok ' + str(v['pred_p_ttft']) if v['pred_p_ttft'] is not None else ''})  "
                      f"ttft p50/p95 {v['ttft_p50'] and round(v['ttft_p50'], 2)}/{v['ttft_p95'] and round(v['ttft_p95'], 2)} s  "
                      f"done p50/p95 {v['done_p50'] and round(v['done_p50'], 1)}/{v['done_p95'] and round(v['done_p95'], 1)} s")
            print(f"   quality {s['quality']}  cost {s['cost']}")
            print(f"   deferral {s['deferral']}  edge {s['edge']}  violations {s['violations']}")
            if "burst" in s:
                print(f"   burst {s['burst']}")
        (d / "summary.json").write_text(json.dumps({"split": a.split, "scenario": scen, "speed": a.speed,
                                                     "edge": a.edge, "slots": cfg["edge"]["slots"], "lat_cells": not a.no_lat_cells, "lat_refresh": not a.no_lat_refresh, "cloud_slow": a.cloud_slow, "faults": a.faults, "label_noise": a.label_noise, "t1_latency": t1_lat, "seeds": summaries}, indent=1))
        print(f"wrote {d}/summary.json")


if __name__ == "__main__":
    main()
