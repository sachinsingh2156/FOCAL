"""Cloud-model comparison table.

For gemini-4-carbon (headline) and each cheaper cloud model run with FOCAL_CLOUD=<v>:
- the cloud model alone on the test cloud-eligible requests (520): mean P(good) of its answers,
  median time to first text and to completion, mean $ per call;
- simulated steady and burst test days (10 seeds) with that model as the cloud tier: FOCAL and
  cloud-only, with Δ = FOCAL − policy and its paired 95% CI (from run_baselines' text summary).
Writes runs/variants/summary.json and summary.md.
Run: python scripts/variants_summary.py
"""
from __future__ import annotations

import json
import re
import statistics as st
from pathlib import Path

VARIANTS = [("", "gemini-4-carbon"), ("flash", "gemini-3.8-flash"), ("lite", "gemini-3.5-flash-lite"),
            ("haiku", "claude-haiku-5.5"), ("luna", "gpt-6-luna")]
POL = ["focal", "cloud_only", "tools_first", "learned_router", "learned_router_gate", "privacy_gate", "oracle"]


def base(v: str) -> Path:
    return Path("runs/baselines") if not v else Path(f"runs/variants/{v}/baselines")


def deltas(txt: Path) -> dict[str, tuple[float, float, float]]:
    out = {}
    if not txt.exists():
        return out
    for line in txt.read_text().splitlines():
        m = re.match(r"^(\S+)\s+([\d.]+)\s+([+-][\d.]+) \[([+-][\d.]+),([+-][\d.]+)\]", line)
        if m:
            out[m.group(1)] = (float(m.group(3)), float(m.group(4)), float(m.group(5)))
    return out


def cloud_alone(v: str) -> dict:
    suf = f"_{v}" if v else ""
    rp = Path(f"runs/sim/replay_test{suf}.jsonl")
    rows = Path(f"runs/cloud{suf}/test.jsonl")
    if not rp.exists() or not rows.exists():
        return {}
    pg = []
    for r in map(json.loads, open(rp)):
        for k in ("T3", "T3R"):
            if k in r["opts"] and r["opts"][k]["p_good"] is not None:
                pg.append(r["opts"][k]["p_good"])
    R = [json.loads(l) for l in open(rows)]
    ok = [r for r in R if r.get("ok")]
    prov = {}
    for r in ok:
        p = "openrouter" if "/" in (r.get("served_model") or "") else "direct"
        prov[p] = prov.get(p, 0) + 1
    return {"n": len(pg), "p_good": round(st.mean(pg), 3) if pg else None,
            "ttft_s_median": round(st.median(r["ttft_ms"] for r in ok) / 1000, 2),
            "done_s_median": round(st.median(r["total_ms"] for r in ok) / 1000, 2),
            "usd_per_call": round(st.mean(r["usd"] for r in ok), 5), "providers": prov}


def main() -> None:
    out = {}
    for v, name in VARIANTS:
        b = base(v)
        rec = {"model": name, "cloud_alone_test": cloud_alone(v)}
        for scen in ("steady", "burst"):
            jf = b / f"test_{scen}.json"
            if not jf.exists():
                continue
            P = json.loads(jf.read_text())["policies"]
            D = deltas(b / f"test_{scen}.txt")
            rec[scen] = {p: {"p_good": round(P[p]["p_good"], 3), "cloud_usd": round(P[p]["cloud_usd"], 2),
                             "local_usd": round(P[p]["local_usd"], 2), "sla_interactive": round(P[p]["sla_interactive"], 3),
                             "sla_burst": None if P[p].get("sla_burst") is None else round(P[p]["sla_burst"], 3),
                             "violations": P[p]["engine_violations"],
                             "cloud_share": round(P[p]["final_share"].get("cloud", 0.0), 3),
                             "delta": D.get(p)} for p in POL if p in P}
        out[v or "carbon"] = rec
    Path("runs/variants").mkdir(parents=True, exist_ok=True)
    Path("runs/variants/summary.json").write_text(json.dumps(out, indent=1))

    def f(x, k="p_good"):
        return "—" if x is None else f"{x[k]:.3f}" if isinstance(x, dict) else str(x)

    def d(x):
        return "—" if not x or not x.get("delta") else "{:+.3f} [{:+.3f}, {:+.3f}]".format(*x["delta"])
    L = ["# Cloud-model comparison (test split)", "",
         "## The cloud model alone (520 test cloud-eligible requests)", "",
         "| Cloud model | P(good) of its answers | First text, median s | Done, median s | $ per call |", "|---|---|---|---|---|"]
    for k, r in out.items():
        c = r["cloud_alone_test"]
        if c:
            L.append(f"| {r['model']} | {c['p_good']:.3f} | {c['ttft_s_median']} | {c['done_s_median']} | {c['usd_per_call']:.4f} |")
    L += ["", "## Steady day, 10 seeds: FOCAL and cloud-only with each cloud model", "",
          "| Cloud model | FOCAL P(good) | FOCAL cloud $ | FOCAL SLA-I | FOCAL cloud share | Cloud-only P(good) | Cloud-only $ | Cloud-only SLA-I | Δ FOCAL − cloud-only | Δ FOCAL − tools-first | Δ FOCAL − learned router + gate |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    for k, r in out.items():
        s = r.get("steady")
        if not s:
            continue
        fo, co = s["focal"], s["cloud_only"]
        L.append(f"| {r['model']} | {fo['p_good']:.3f} | {fo['cloud_usd']:.2f} | {fo['sla_interactive']:.3f} | {fo['cloud_share']:.3f} | "
                 f"{co['p_good']:.3f} | {co['cloud_usd']:.2f} | {co['sla_interactive']:.3f} | {d(co)} | {d(s.get('tools_first'))} | {d(s.get('learned_router_gate'))} |")
    L += ["", "## Burst day, 10 seeds", "", "| Cloud model | FOCAL P(good) | FOCAL burst SLA | Cloud-only P(good) | Cloud-only burst SLA | Δ FOCAL − cloud-only |", "|---|---|---|---|---|---|"]
    for k, r in out.items():
        s = r.get("burst")
        if not s:
            continue
        fo, co = s["focal"], s["cloud_only"]
        L.append(f"| {r['model']} | {fo['p_good']:.3f} | {fo['sla_burst']} | {co['p_good']:.3f} | {co['sla_burst']} | {d(co)} |")
    Path("runs/variants/summary.md").write_text("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()
