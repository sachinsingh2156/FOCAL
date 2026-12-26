"""One-at-a-time sensitivity on the simulator inputs that have no published source.

Each input in SETTINGS is moved to a low and a high value with everything else at its central
value, and the test day (steady and burst, 10 seeds) is rerun for FOCAL and the policies it is
compared against. Inputs with their own analyses elsewhere are not repeated here: quality bars
(FOCAL_BAR_SHIFT), pack coverage (RQ3), outage model (--outages stress), edge slots
(--slots 4), CPU edge (--edge edge_cpu), label noise (RQ2).

Writes runs/sensitivity/summary.json and .txt; raw outputs in runs/sensitivity/raw/.
Run: python scripts/sensitivity.py [--seeds 0 1 ... 9] [--jobs 4]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

OUT = Path("runs/sensitivity")
POLICIES = ["focal", "tools_first", "cloud_only", "learned_router_gate", "routellm_gate", "frugalgpt_gate", "privacy_gate"]
GATED = ["tools_first", "learned_router_gate", "routellm_gate", "frugalgpt_gate", "privacy_gate"]

# name: (what it is, why unsourced, [(label, args), (label, args)])
SETTINGS = {
    "device_mid": ("share of students with a mid-range device (central 0.80)",
                   "PISA gives 0.92 with a computer; the cut to 0.80 for shared or low-spec machines is ours",
                   [("0.70", ["--set", "population.device={MID: 0.70, LOW: 0.28, NONE: 0.02}"]),
                    ("0.92", ["--set", "population.device={MID: 0.92, LOW: 0.06, NONE: 0.02}"])]),
    "net_penalty": ("cloud latency penalty on degraded / intermittent links (central ×1.5+1 s, ×2+3 s)",
                    "no measurement for school home links",
                    [("half", ["--set", "network.DEGRADED={mult: 1.25, add_s: 0.5}", "network.INTERMITTENT={mult: 1.5, add_s: 1.5}"]),
                     ("double", ["--set", "network.DEGRADED={mult: 2.0, add_s: 2.0}", "network.INTERMITTENT={mult: 3.0, add_s: 6.0}"])]),
    "admission": ("edge admission limit, waiting requests (central 16)", "design choice",
                  [("8", ["--set", "edge.admission_limit=8"]), ("32", ["--set", "edge.admission_limit=32"])]),
    "retry": ("deferral retry interval, s (central 60)", "design choice",
              [("30", ["--set", "deferral.retry_s=30"]), ("300", ["--set", "deferral.retry_s=300"])]),
    "pack_cov": ("offline-pack coverage in the connected school (central 0.5)", "depends on the syllabus calendar",
                 [("0.25", ["--set", "cache.packs.coverage=0.25"]), ("0.75", ["--set", "cache.packs.coverage=0.75"])]),
    "usd_per_q": ("dollar value of one unit of quality below the floor (central $1)", "institution's choice",
                  [("$0.5", ["--set", "policy.below_floor.usd_per_q=0.5"]), ("$2", ["--set", "policy.below_floor.usd_per_q=2.0"])]),
    "device_speed": ("on-device tokens/s (central; low and high ends of the benchmark range)", "benchmarks of other models, scaled",
                     [("low", ["--speed", "low"]), ("high", ["--speed", "high"])]),
}


def run(name: str, label: str, args: list[str], scen: str, seeds: list[str]) -> dict:
    tag = f"_sens_{name}_{label.replace('$', '').replace('.', 'p')}"
    raw = OUT / "raw"
    path = raw / f"test_{scen}{tag}.json"
    if not path.exists():
        cmd = [sys.executable, "scripts/run_baselines.py", "--split", "test", "--scenario", scen, "--seeds", *seeds,
               "--only", *POLICIES, "--tag", tag, "--out", str(raw), *args]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)
        if not path.exists():                 # --speed / --cost_setting add their own tag parts
            path = next(raw.glob(f"test_{scen}*{tag}.json"))
    return json.loads(path.read_text())["policies"]


def row(pol: dict) -> dict:
    f = pol["focal"]
    r = {"focal_p_good": f["p_good"], "focal_cloud_usd": f["cloud_usd"], "focal_sla_i": f["sla_interactive"],
         "focal_sla_burst": f.get("sla_burst"), "focal_engine_viol": f["engine_violations"], "focal_teacher_min": f["teacher_min"]}
    for p in POLICIES[1:]:
        r[f"delta_{p}"] = pol[p]["focal_minus_p_good"]
    worst = min(GATED, key=lambda p: pol[p]["focal_minus_p_good"][0])
    r["closest_gated"] = worst
    r["closest_gated_delta"] = pol[worst]["focal_minus_p_good"]
    r["beats_all_gated"] = all(pol[p]["focal_minus_p_good"][1] > 0 for p in GATED)
    return r


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", nargs="+", default=[str(s) for s in range(10)])
    ap.add_argument("--jobs", type=int, default=1, help="simulations to run at the same time")
    a = ap.parse_args()
    (OUT / "raw").mkdir(parents=True, exist_ok=True)
    res: dict = {"settings": {}, "central": {}}
    for scen in ["steady", "burst"]:
        base = Path(f"runs/baselines/test_{scen}.json")
        res["central"][scen] = row(json.loads(base.read_text())["policies"])
    if a.jobs > 1:      # fill runs/sensitivity/raw first; the loop below then only reads it
        with ThreadPoolExecutor(a.jobs) as ex:
            list(ex.map(lambda j: run(*j, a.seeds), [(n, lb, ar, sc) for n, (_, _, lv) in SETTINGS.items() for lb, ar in lv for sc in ("steady", "burst")]))
    for name, (what, why, levels) in SETTINGS.items():
        res["settings"][name] = {"what": what, "why_unsourced": why, "levels": {}}
        for label, args in levels:
            res["settings"][name]["levels"][label] = {scen: row(run(name, label, args, scen, a.seeds))
                                                      for scen in ["steady", "burst"]}
            print(f"{name} {label} done", flush=True)
    cells = [(scen, by[scen]) for st_ in res["settings"].values() for by in st_["levels"].values() for scen in by]
    steady = [r for scen, r in cells if scen == "steady"]
    burst = [r for scen, r in cells if scen == "burst"]
    worst = min(cells, key=lambda c: c[1]["closest_gated_delta"][1])
    res["aggregate"] = {
        "runs": len(cells), "beats_all_gated": sum(r["beats_all_gated"] for _, r in cells),
        "min_delta_lower_ci": worst[1]["closest_gated_delta"][1], "min_delta_point": min(r["closest_gated_delta"][0] for _, r in cells),
        "worst_setting": next(f"{n} {l} {sc}" for n, st_ in res["settings"].items() for l, by in st_["levels"].items()
                              for sc in by if by[sc] is worst[1]),
        "steady_p_good_range": [min(r["focal_p_good"] for r in steady), max(r["focal_p_good"] for r in steady)],
        "steady_sla_i_range": [min(r["focal_sla_i"] for r in steady), max(r["focal_sla_i"] for r in steady)],
        "burst_sla_b_range": [min(r["focal_sla_burst"] for r in burst), max(r["focal_sla_burst"] for r in burst)],
        "max_engine_violations": max(r["focal_engine_viol"] for _, r in cells)}
    (OUT / "summary.json").write_text(json.dumps(res, indent=1))

    lines = ["One-at-a-time sensitivity, test split, 10 seeds. Δ = FOCAL − closest gated policy (95% CI).",
             f"{'input':14s} {'level':7s} {'scen':6s} {'P(good)':>7s} {'cloud$':>7s} {'SLA-I':>6s} {'SLA-B':>6s} {'eng.v':>5s}"
             f" {'closest gated':20s} {'Δ [CI]':>24s} {'beats all gated':>15s}"]

    def fmt(name, label, scen, r):
        d = r["closest_gated_delta"]
        slab = "—" if r["focal_sla_burst"] is None else f"{r['focal_sla_burst']:.3f}"
        return (f"{name:14s} {label:7s} {scen:6s} {r['focal_p_good']:7.3f} {r['focal_cloud_usd']:7.2f} {r['focal_sla_i']:6.3f} "
                f"{slab:>6s} {r['focal_engine_viol']:5.1f} {r['closest_gated']:20s} {d[0]:+.3f} [{d[1]:+.3f},{d[2]:+.3f}]"
                f" {'yes' if r['beats_all_gated'] else 'NO':>15s}")
    for scen in ["steady", "burst"]:
        lines.append(fmt("central", "—", scen, res["central"][scen]))
    for name, s in res["settings"].items():
        for label, by in s["levels"].items():
            for scen in ["steady", "burst"]:
                lines.append(fmt(name, label, scen, by[scen]))
    lines.append("")
    for name, s in res["settings"].items():
        lines.append(f"{name}: {s['what']}. Unsourced because: {s['why_unsourced']}.")
    (OUT / "summary.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
