"""Markdown tables from the run_baselines.py outputs.

    python scripts/baselines_tables.py   → runs/baselines/tables.md
"""
from __future__ import annotations

import json
from pathlib import Path

B = Path("runs/baselines")
NAMES = {"focal": "**FOCAL**", "random": "random (matched cloud $)", "edurouter_gate": "edurouter + gate",
         "conf_cascade_gate": "conf_cascade + gate", "consroute_gate": "consroute + gate",
         "fairtutor_gate": "fairtutor + gate"}
MAIN = ["focal", "oracle", "random", "cloud_only", "device_only", "edge_only", "tools_first", "privacy_gate",
        "edurouter", "edurouter_gate", "conf_cascade", "conf_cascade_gate", "consroute", "consroute_gate",
        "fairtutor", "fairtutor_gate"]
ABL = {"abl_no_t0": "no T0 (tools)", "abl_pairwise": "pairwise skip-ahead instead of plan enumeration",
       "abl_no_skip": "no skip-ahead (always the full cascade)", "abl_no_defer": "no deferral",
       "abl_no_failsafe": "no fail-safe label rules", "abl_one_latency": "one latency distribution per tier (no cells, no refresh)",
       "abl_no_refresh": "no latency refresh", "abl_old_below_floor": "old below-floor rule (v = ∞)",
       "abl_queue_blind": "queue-blind planner", "abl_no_cache": "no semantic cache or offline packs"}
EDGES = [("test_burst", "GPU 4"), ("test_burst_edge_gpu_s1_central", "GPU 1"), ("test_burst_edge_cpu_s2_central", "CPU 2")]
RQ6 = ["focal", "abl_queue_blind", "abl_no_cache", "oracle", "tools_first", "edge_only", "device_only", "cloud_only",
       "edurouter_gate", "conf_cascade_gate", "consroute_gate", "fairtutor_gate", "random"]


def load(name):
    return json.load(open(B / f"{name}.json"))["policies"]


def ci(x, nd=3, scale=1.0):
    if not x:
        return "—"
    m, lo, hi = (v * scale for v in x)
    s = lambda v: f"{v:+.{nd}f}".replace("-", "−")  # noqa: E731
    return f"{s(m)} [{s(lo)}, {s(hi)}]"


def f(v, nd=2):
    return "—" if v is None else f"{v:,.{nd}f}"


def main_table(P):
    out = ["| Policy | P(good) | Δ P(good), FOCAL − policy [95% CI] | Cloud $ / day | Local $ / day | Δ $ per 100 requests [CI] "
           "| Energy kJ | Interactive SLA | Engine violations | Safeguarding answered by AI | Classifier violations | Imputed |",
           "|" + "---|" * 12]
    for k in MAIN:
        m = P[k]
        b = k == "focal"
        out.append(f"| {NAMES.get(k, k)} | {'**' if b else ''}{m['p_good']:.3f}{'**' if b else ''} | "
                   f"{'—' if b else ci(m.get('focal_minus_p_good'))} | {m['cloud_usd']:.2f} | {m['local_usd']:.2f} | "
                   f"{'—' if b else ci(m.get('focal_minus_cost_per_100'), 2)} | {m['energy_kj']:,.0f} | {m['sla_interactive']:.2f} | "
                   f"{m['engine_violations']:.0f} | {m['safeguarding_answered_by_ai']:.0f} | {m['classifier_violations']:.1f} | {m['imputed']:.1f} |")
    return out


def rq6_table(runs):
    out = ["| Policy | Burst SLA: GPU 4 slots / GPU 1 slot / CPU 2 slots | Interactive done p95 (s) | Edge wait p95 (s) "
           "| Cloud $ / day | P(good) |", "|---|---|---|---|---|---|"]
    for k in RQ6:
        rs = [r[k] for r in runs]
        j = lambda key, nd=2: " / ".join(f(r[key], nd) for r in rs)  # noqa: E731
        name = {"abl_queue_blind": "FOCAL, queue-blind planner", "abl_no_cache": "FOCAL, no cache or packs"}.get(k, NAMES.get(k, k))
        unsrv = f", {rs[0]['unserved']:.0f} unserved" if rs[0]["unserved"] >= 1 else ""
        out.append(f"| {name} | {j('sla_burst')} | {j('done_p95_interactive', 0)} | {j('edge_wait_p95', 0)} | "
                   f"{j('cloud_usd')} | {j('p_good', 3)}{unsrv} |")
    return out


def abl_table(P, burst):
    out = ["| Ablation | P(good) | Δ P(good) [CI] | Cloud $ / day | Interactive SLA | NEAR SLA | Teacher min | Classifier violations | Burst SLA (GPU 4) |",
           "|---|---|---|---|---|---|---|---|---|"]
    for k in ["focal", *ABL]:
        m, bm = P[k], burst[k]
        out.append(f"| {'**FOCAL**' if k == 'focal' else ABL[k]} | {m['p_good']:.3f} | {'—' if k == 'focal' else ci(m.get('focal_minus_p_good'))} | "
                   f"{m['cloud_usd']:.2f} | {m['sla_interactive']:.2f} | {m['sla_near']:.2f} | {m['teacher_min']:,.0f} | "
                   f"{m['classifier_violations']:.1f} | {bm['sla_burst']:.2f} |")
    return out


def main():
    steady, burst = load("test_steady"), load("test_burst")
    runs = [load(n) for n, _ in EDGES]
    md = ["## Steady", *main_table(steady), "", "## Burst (GPU 4)", *main_table(burst), "", "## RQ6", *rq6_table(runs),
          "", "## Ablations (steady)", *abl_table(steady, burst)]
    (B / "tables.md").write_text("\n".join(md) + "\n")
    print("\n".join(md))


if __name__ == "__main__":
    main()
