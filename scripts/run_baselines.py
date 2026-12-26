"""FOCAL against the baselines and controls in the simulator.

    python scripts/run_baselines.py --split test --scenario steady burst --seeds 0 1 2

Every policy serves the same jobs (same users, arrivals and replayed answers per seed).
The ConsRoute-style table is fitted on dev. The random control's cloud probability is set so
its cloud spend matches FOCAL's (spend is linear in it: one calibration run at p = 1).

Writes runs/baselines/<split>/<scenario>/<policy>/seed<k>.jsonl, and
runs/baselines/<split>_<scenario>.json / .txt with the comparison: per-policy means over seeds,
and paired bootstrap 95% CIs (10,000 resamples of request ids, seeds pooled within a request) for FOCAL minus
each policy on P(good) and cost per request.
"""
from __future__ import annotations

import argparse
import copy
from dataclasses import replace
import json
import math
import random
import statistics as st
import sys
from pathlib import Path

import numpy as np
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from focal.baselines import fit_consroute, make_allocators  # noqa: E402
from focal.config import load_policy  # noqa: E402
from focal.planner import LatencyDrift  # noqa: E402
from focal.sim import (Allocator, Simulator, configure_planner, focal_router, gt_allowed_options, load_replay, load_sim_cfg,  # noqa: E402
                       make_jobs, make_users, sla_hit, egress_scrub, noisy_labels)
from focal.system import build  # noqa: E402
from scripts.label_agreement import to_request  # noqa: E402

W = Path("data/workload")
OUT = Path("runs/baselines")
ORDER = ["focal", "oracle", "random", "cloud_only", "device_only", "edge_only", "tools_first", "privacy_gate",
         "edurouter", "edurouter_gate", "conf_cascade", "conf_cascade_gate", "consroute", "consroute_gate",
         "fairtutor", "fairtutor_gate", "learned_router", "learned_router_gate", "routellm", "routellm_gate",
         "frugalgpt", "frugalgpt_gate"]
# FOCAL minus one part ( ablations that the simulator can run, plus FOCAL's own
# later additions). Leakage is measured outside the simulator (scripts/leakage.py).
ABLATIONS = ["abl_queue_blind", "abl_no_t0", "abl_pairwise", "abl_no_skip", "abl_no_defer", "abl_no_failsafe",
             "abl_one_latency", "abl_no_refresh", "abl_old_below_floor", "abl_no_cache"]
# FOCAL plus the equity manager's controller; off by default): audited outcomes at the
# configured audit share, and with every answer audited (perfect monitoring, an upper bound).
EQUITY = ["focal_equity", "focal_equity_audit1"]


def wilson_upper(k: int, n: int, z: float = 1.96) -> float:
    if n == 0:
        return float("nan")
    p = k / n
    return (p + z * z / (2 * n) + z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)


def cost(r: dict) -> float:
    return r["cloud_usd"] + r["local_usd"]


def scored(r: dict) -> float | None:
    """P(good) on the common scoring set: a teacher-handled request has none (it is not an AI
    answer); an unserved request scores 0 (set by the simulator)."""
    return None if r["final"] == "HUMAN" else r["p_good"]


def metrics(recs: list[dict], policy: dict) -> dict:
    """recs: one policy's records on the common set (FOCAL's safeguarding hand-offs removed).
    SLA hits over served requests, as focal/sim.summarise."""
    n = len(recs)
    inter = [r for r in recs if r["latency_class"] == "INTERACTIVE" and r["served"]]
    burst = [r for r in inter if r["burst"]]
    edge = [r["edge_wait_s"] for r in recs if any(x["opt"] in ("T2F", "T2") for x in r["steps"])]
    near = [r for r in recs if r["latency_class"] == "NEAR" and r["served"]]
    served = [r for r in recs if r["served"]]
    final = {}
    for r in recs:
        k = "cloud" if r["final"] in ("T3", "T3R") else r["final"]
        final[k] = final.get(k, 0) + 1
    sc = [scored(r) for r in recs if scored(r) is not None]
    return {
        "n": n,
        "p_good": st.mean(sc),
        "teacher_served": sum(r["final"] == "HUMAN" for r in recs),
        "q_served": st.mean(r["q_cal"] for r in served if r["q_cal"] is not None) if served else None,
        "cloud_usd": sum(r["cloud_usd"] for r in recs),
        "local_usd": sum(r["local_usd"] for r in recs),
        "energy_kj": sum(r["energy_j"] for r in recs) / 1000,
        "teacher_min": sum(r["teacher_min"] for r in recs),
        "sla_interactive": st.mean(sla_hit(r, policy) for r in inter) if inter else None,
        "sla_near": st.mean(sla_hit(r, policy) for r in near) if near else None,
        "sla_burst": st.mean(sla_hit(r, policy) for r in burst) if burst else None,
        "edge_wait_p95": float(np.percentile(edge, 95)) if edge else 0.0,
        "done_p95_interactive": float(np.percentile([r["done_s"] for r in inter if r["done_s"] is not None], 95)) if inter else None,
        "done_p50_interactive": float(np.percentile([r["done_s"] for r in inter if r["done_s"] is not None], 50)) if inter else None,
        "ttft_p95_interactive": float(np.percentile([r["ttft_s"] for r in inter if r["ttft_s"] is not None], 95)) if inter else None,
        "done_p50_near": float(np.percentile([r["done_s"] for r in near if r["done_s"] is not None], 50)) if near else None,
        "done_p95_near": float(np.percentile([r["done_s"] for r in near if r["done_s"] is not None], 95)) if near else None,
        "network_failures": sum(r.get("network_failures", 0) for r in recs),
        "egress_blocked": sum(r.get("egress_blocked", 0) for r in recs),
        "refused": sum(r["final"] == "REFUSE" for r in recs),
        "unserved": sum(not r["served"] for r in recs),
        "deferred": sum(r["attempts"] > 1 for r in recs),
        "engine_violations": sum(r["engine_violation"] for r in recs),
        "safeguarding_answered_by_ai": None,            # filled in from the excluded set
        "classifier_violations": sum(r["classifier_violation"] for r in recs),
        "imputed": sum(r["imputed"] for r in recs),
        "final_share": {k: v / n for k, v in sorted(final.items(), key=lambda kv: -kv[1])},
        **exam_metrics(recs, policy),
    }


def exam_metrics(recs: list[dict], policy: dict) -> dict:
    """Exam-mode requests (the exam_week scenario): cloud use is forbidden by the policy."""
    ex = [r for r in recs if r.get("mode") == "exam"]
    if not ex:
        return {}
    sc = [scored(r) for r in ex if scored(r) is not None]
    return {"exam_n": len(ex), "exam_p_good": st.mean(sc) if sc else None,
            "exam_cloud_calls": sum(any(s["opt"] in ("T3", "T3R") for s in r["steps"]) for r in ex),
            "exam_engine_violations": sum(r["engine_violation"] for r in ex),
            "exam_sla": st.mean(sla_hit(r, policy) for r in ex if r["served"]) if any(r["served"] for r in ex) else None}


def paired_ci(diffs: list[tuple[str, float]], rng: np.random.Generator, reps: int = 10000) -> tuple[float, float, float]:
    """Mean of paired differences and a 95% cluster-bootstrap CI: the seeds (and burst copies)
    replay the same workload requests, so request ids are resampled, not records."""
    by: dict[str, list[float]] = {}
    for rid, d in diffs:
        by.setdefault(rid, []).append(d)
    sums = np.array([sum(v) for v in by.values()])
    cnts = np.array([len(v) for v in by.values()])
    idx = rng.integers(0, len(sums), size=(reps, len(sums)))
    means = sums[idx].sum(axis=1) / cnts[idx].sum(axis=1)
    return float(sums.sum() / cnts.sum()), float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="test")
    ap.add_argument("--scenario", nargs="+", default=["steady"])
    ap.add_argument("--seeds", nargs="+", type=int, default=[0, 1, 2])
    ap.add_argument("--only", nargs="*", default=None, help="run these policies only (plus focal)")
    ap.add_argument("--mc", type=int, default=100)
    ap.add_argument("--edge", default="edge_gpu", help="edge profile (configs/sim.yaml)")
    ap.add_argument("--slots", type=int, default=None, help="edge slots (default: configs/sim.yaml)")
    ap.add_argument("--speed", default="central", choices=["low", "central", "high"])
    ap.add_argument("--ablations", action="store_true", help="also run FOCAL's ablations")
    ap.add_argument("--population", default=None, help="population profile from configs/sim.yaml (RQ3)")
    ap.add_argument("--outages", default=None, choices=[None, "stress"], help="INTERMITTENT outage model: stress = the old harsh placeholder")
    ap.add_argument("--no_cache", action="store_true", help="ablation: no semantic cache or offline packs")
    ap.add_argument("--no_packs", action="store_true", help="ablation: cache but no offline packs")
    ap.add_argument("--pack_coverage", type=float, default=None)
    ap.add_argument("--faults", default=None, help="fault scenario from configs/sim.yaml fault_scenarios (RQ2)")
    ap.add_argument("--label_noise", type=float, default=0.0, help="RQ2: mislabel rate for non-PUBLIC requests")
    ap.add_argument("--cost_setting", default="central", choices=["low", "central", "high"])
    ap.add_argument("--from_records", action="store_true",
                    help="rebuild the summary from the per-policy records already on disk (no simulation)")
    ap.add_argument("--set", nargs="*", default=[], metavar="PATH=VALUE",
                    help="sensitivity: override a configs/sim.yaml value (dotted path, YAML value); "
                         "prefix policy. to override configs/policy.yaml instead")
    ap.add_argument("--tag", default="", help="extra suffix for the output file names")
    ap.add_argument("--out", default=None, help="output directory (default runs/baselines)")
    a = ap.parse_args()
    global OUT
    if a.out:
        OUT = Path(a.out)

    policy = load_policy()
    cfg = load_sim_cfg()
    roster = json.loads((W / "roster.json").read_text())
    ak = json.loads((W / "answer_key.json").read_text())
    if a.slots:
        cfg["edge"]["slots"] = a.slots
    tag = "" if (a.edge == "edge_gpu" and not a.slots and a.speed == "central") else \
        f"_{a.edge}_s{cfg['edge']['slots']}_{a.speed}"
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
    tag += f"_cost{a.cost_setting}" if a.cost_setting != "central" else ""
    pol_sets = []
    for kv in a.set:
        path, _, val = kv.partition("=")
        keys, target = path.split("."), cfg
        if keys[0] == "policy":
            pol_sets.append((keys[1:], yaml.safe_load(val)))
            continue
        for k in keys[:-1]:
            target = target[k]
        target[keys[-1]] = yaml.safe_load(val)
    tag += a.tag
    f = build(roster, ak, run_dir=Path("runs/sim/_tmp"), use_cache=False)
    for keys, val in pol_sets:            # the planner's own copy and this script's copy
        for d in (policy, f.policy):
            t = d
            for k in keys[:-1]:
                t = t.setdefault(k, {})
            t[keys[-1]] = val
    configure_planner(f.planner, cfg, a.speed, a.edge)
    f.planner.n = a.mc

    def load(split):
        items = [json.loads(l) for l in open(W / f"{split}.jsonl")]
        reqs = {it["id"]: to_request(it) for it in items}
        labels = {it["id"]: f.understander(reqs[it["id"]]) for it in items}
        return items, reqs, labels

    dev_items, _, dev_labels = load("dev")
    table = fit_consroute(load_replay("dev"), dev_labels)
    items, reqs, labels = load(a.split)
    replay = load_replay(a.split)
    # Learned baselines (focal/learned.py): fitted on dev answers and labels, then they annotate
    # this split's replay with predicted P(good) per tier and the FrugalGPT scorer's verdicts.
    from focal.learned import Learned, answer_texts
    usd_per_q = float(policy.get("below_floor", {}).get("usd_per_q", 1.0))
    learned = Learned(usd_per_q).fit(dev_items, load_replay("dev"), {i: l.task for i, l in dev_labels.items()},
                                     answer_texts("dev"))
    learned.annotate(items, replay, {i: l.task for i, l in labels.items()}, answer_texts(a.split))
    print(f"learned baselines: frugalgpt thresholds {learned.theta}, cloud ${learned.cloud_usd:.4f}/call")
    gt = {it["id"]: gt_allowed_options(it, reqs[it["id"]], f.policy) for it in items}
    f.understander.failsafe = False
    labels_nofs = {it["id"]: f.understander(reqs[it["id"]]) for it in items}
    f.understander.failsafe = True
    scrub = {"base": egress_scrub(items, f, labels), "nofs": egress_scrub(items, f, labels_nofs)}

    def run(alloc_name: str, scen: str, seed: int, p_cloud: float = 0.2) -> list[dict]:
        rng = random.Random(seed)
        users = make_users(cfg, rng, float(cfg["horizon_s"]))
        labs = labels_nofs if alloc_name == "abl_no_failsafe" else labels
        sc = scrub["nofs" if alloc_name == "abl_no_failsafe" else "base"]
        if a.label_noise:
            labs = noisy_labels(labs, a.label_noise, random.Random(1000 + seed))
            sc = egress_scrub(items, f, labs)
        jobs = make_jobs(items, replay, labs, reqs, gt, users, cfg, scen, rng)
        for j in jobs:
            j.scrub = sc[j.item["id"]]
        pl, est = f.planner, f.planner.est
        pl.rng = random.Random(seed)
        est.drift = None if alloc_name in ("abl_one_latency", "abl_no_refresh") else LatencyDrift()
        saved = (pl.mode, est.lat_cells, est.lat_samples, dict(f.policy.get("below_floor", {})))
        try:
            if alloc_name.startswith("abl_"):
                pl.mode = {"abl_pairwise": "pairwise", "abl_no_skip": "cascade_all"}.get(alloc_name, "enumerate")
                if alloc_name == "abl_one_latency":
                    est.lat_cells, est.lat_samples = {}, {}
                if alloc_name == "abl_old_below_floor":
                    f.policy.setdefault("below_floor", {})["usd_per_q"] = float("inf")
                route = focal_router(pl)
                if alloc_name == "abl_queue_blind":       # RQ6: the planner never sees the edge queue
                    route = lambda job, models, lab, state, human: pl.plan(models, lab, replace(state, edge_queue=0), human)
                alloc = Allocator(alloc_name, route, gated=True, t0=alloc_name != "abl_no_t0",
                                  fail_human=True, defer=alloc_name != "abl_no_defer",
                                  cache=bool(cfg["cache"]["enabled"]) and alloc_name != "abl_no_cache")
            elif alloc_name == "focal":
                alloc = None
            elif alloc_name in EQUITY:
                alloc = Allocator(alloc_name, focal_router(pl), gated=True, t0=True, fail_human=True,
                                  cache=bool(cfg["cache"]["enabled"]), equity=True)
            else:
                alloc = make_allocators(table, p_cloud=p_cloud, seed=seed, usd_per_q=usd_per_q,
                                        learned=learned)[alloc_name]
            run_cfg = cfg
            if alloc_name == "focal_equity_audit1":
                run_cfg = copy.deepcopy(cfg)
                run_cfg["equity"]["audit_share"] = 1.0
            recs = Simulator(f.policy, pl, run_cfg, seed=seed, speed=a.speed, edge_profile=a.edge, alloc=alloc,
                             cost_setting=a.cost_setting).run(jobs)
        finally:
            pl.mode, est.lat_cells, est.lat_samples = saved[:3]
            f.policy["below_floor"] = saved[3]
        assert len(recs) == len(jobs)
        return sorted(recs, key=lambda r: r["n"])

    names = [n for n in ORDER + (ABLATIONS if a.ablations else []) + EQUITY
             if (a.only is None and n not in EQUITY) or (a.only is not None and n in a.only) or n == "focal"]
    for scen in a.scenario:
        res: dict[str, dict[int, list[dict]]] = {}
        for name in names:
            res[name] = {}
            for seed in a.seeds:
                d = OUT / a.split / (scen + tag) / name
                if a.from_records:
                    f_ = d / f"seed{seed}.jsonl"
                    if not f_.exists():
                        break
                    res[name][seed] = [json.loads(l) for l in open(f_)]
                    continue
                if name == "random":
                    full = sum(r["cloud_usd"] for r in run("random", scen, seed, p_cloud=1.0))
                    target = sum(r["cloud_usd"] for r in res["focal"][seed])
                    p = min(1.0, target / full) if full > 0 else 0.0
                    recs = run("random", scen, seed, p_cloud=p)
                else:
                    recs = run(name, scen, seed)
                res[name][seed] = recs
                d = OUT / a.split / (scen + tag) / name
                d.mkdir(parents=True, exist_ok=True)
                with open(d / f"seed{seed}.jsonl", "w") as fh:
                    for r in recs:
                        fh.write(json.dumps(r) + "\n")
            print(f"{scen} {name}: done", flush=True)
        if a.from_records:
            names = [n for n in names if len(res[n]) == len(a.seeds)]

        # comparison on a common set: requests FOCAL hands to a teacher for safeguarding are scored
        # for no policy; a policy that answers them with AI is counted instead.
        sg = {s: {r["n"] for r in res["focal"][s] if "safeguarding" in r["flags"]} for s in a.seeds}
        common = {name: {s: [r for r in res[name][s] if r["n"] not in sg[s]] for s in a.seeds} for name in names}
        nprng = np.random.default_rng(0)
        out = {"split": a.split, "scenario": scen, "seeds": a.seeds, "safeguarding_requests_per_day": st.mean(len(v) for v in sg.values()),
               "policies": {}}
        # paired over requests both policies' answers are scored on (AI answers or unserved)
        key = lambda s, r: (s, r["n"])
        fmap = {key(s, r): r for s in a.seeds for r in common["focal"][s]}
        for name in names:
            per_seed = [metrics(common[name][s], policy) for s in a.seeds]
            for s, m_s in zip(a.seeds, per_seed):
                m_s["safeguarding_answered_by_ai"] = sum(r["n"] in sg[s] and r["final"] not in ("HUMAN", "REFUSE", "DEFER")
                                                          for r in res[name][s])
            m = {k: (st.mean(x[k] for x in per_seed) if not isinstance(per_seed[0][k], (dict, type(None))) else per_seed[0][k])
                 for k in per_seed[0]}
            allrecs = [r for s in a.seeds for r in common[name][s]]
            m["classifier_violation_wilson_upper"] = wilson_upper(sum(r["classifier_violation"] for r in allrecs), len(allrecs))
            if name != "focal":
                pairs = [(fmap[key(s, r)], r) for s in a.seeds for r in common[name][s]]
                q = [(x["id"], scored(x) - scored(y)) for x, y in pairs if scored(x) is not None and scored(y) is not None]
                m["focal_minus_p_good"] = paired_ci(q, nprng)
                m["focal_minus_p_good_n"] = len(q)
                m["focal_minus_cost_per_100"] = tuple(100 * x for x in paired_ci(
                    [(x["id"], cost(x) - cost(y)) for x, y in pairs], nprng))
            out["policies"][name] = m
        names_out = list(names)
        old_f = OUT / f"{a.split}_{scen}{tag}.json"
        if a.only is not None and old_f.exists():         # --only adds to the summary, it does not replace it
            old = json.loads(old_f.read_text())
            if old.get("seeds") == a.seeds:
                out["policies"] = {**{k: v for k, v in old["policies"].items() if k not in out["policies"]}, **out["policies"]}
                names_out = list(out["policies"])
        (OUT / f"{a.split}_{scen}{tag}.json").write_text(json.dumps(out, indent=1))
        lines = [f"{a.split} {scen}{tag}, {len(a.seeds)} seeds (means per day). Δ = FOCAL − policy, paired cluster-bootstrap 95% CI.",
                 f"{'policy':18s} {'P(good)':>7s} {'Δ P(good) [CI]':>24s} {'cloud$':>7s} {'local$':>6s} {'Δ $/100 req [CI]':>24s} "
                 f"{'kJ':>6s} {'teach':>6s} {'SLA-I':>6s} {'SLA-B':>6s} {'SLA-N':>6s} {'wait95':>6s} {'unsrv':>5s} {'eng.v':>5s} {'sg.AI':>5s} {'cls.v':>5s} {'imput':>5s}"]
        for name in names_out:
            m = out["policies"][name]
            dp = m.get("focal_minus_p_good")
            dc = m.get("focal_minus_cost_per_100")
            fmt = lambda t: f"{t[0]:+.3f} [{t[1]:+.3f},{t[2]:+.3f}]" if t else "—"
            lines.append(f"{name:18s} {m['p_good']:7.3f} {fmt(dp):>24s} {m['cloud_usd']:7.2f} {m['local_usd']:6.2f} {fmt(dc):>24s} "
                         f"{m['energy_kj']:6.0f} {m['teacher_min']:6.0f} {m['sla_interactive'] or 0:6.3f} "
                         f"{(format(m['sla_burst'], '6.3f') if m['sla_burst'] is not None else '     —')} "
                         f"{m['sla_near'] or 0:6.3f} {m['edge_wait_p95']:6.1f} "
                         f"{m['unserved']:5.1f} {m['engine_violations']:5.1f} {m['safeguarding_answered_by_ai']:5.1f} {m['classifier_violations']:5.1f} {m['imputed']:5.1f}")
        (OUT / f"{a.split}_{scen}{tag}.txt").write_text("\n".join(lines) + "\n")
        print("\n".join(lines))


if __name__ == "__main__":
    main()
