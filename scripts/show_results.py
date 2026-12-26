"""Print the main results from the files in runs/.

    python scripts/show_results.py            # the results as they are in runs/ now
    python scripts/show_results.py --check    # also compare them with results_expected.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

R = Path(__file__).resolve().parents[1]
NAMES = {"focal": "FOCAL", "tools_first": "Tools first, no cloud", "learned_router_gate": "Trained router + policy",
         "routellm_gate": "RouteLLM-style + policy", "privacy_gate": "Privacy gate only", "edurouter_gate": "EduRouter-style + policy",
         "fairtutor_gate": "FairTutor-style + policy", "frugalgpt_gate": "FrugalGPT-style + policy",
         "conf_cascade_gate": "Confidence cascade + policy", "consroute_gate": "ConsRoute-style + policy", "cloud_only": "Cloud only",
         "learned_router": "Trained router", "routellm": "RouteLLM-style", "edge_only": "School server only",
         "device_only": "Device only", "random": "Random choice", "oracle": "Oracle"}


def load(p: str):
    return json.loads((R / p).read_text())


def collect() -> dict[str, float]:
    st, sh = load("runs/baselines/test_steady.json")["policies"], load("runs/extra_steady.json")
    bu, out = load("runs/baselines/test_burst.json")["policies"], {}
    for p in NAMES:
        x = sh[p]["all"] if p != "focal" else {"policy": sh["cloud_only"]["all"]["focal"]}
        ns = sh[p]["no_school_data"]["policy"] if p != "focal" else sh["cloud_only"]["no_school_data"]["focal"]
        out[f"{p}/p_good"], out[f"{p}/p_good_no_school_data"] = x["policy"], ns
        if p != "focal":
            out[f"{p}/focal_minus"], (out[f"{p}/ci_low"], out[f"{p}/ci_high"]) = x["tpl"][0], x["tpl"][1]
        for k in ("cloud_usd", "sla_interactive", "engine_violations", "classifier_violations"):
            out[f"{p}/{k}"] = st[p][k]
    m = sh["cloud_only"]["measured_no_school_data"]
    out.update({"measured_no_school_data/focal": m["focal"], "measured_no_school_data/cloud_only": m["policy"]})
    f = st["focal"]["final_share"]
    out.update({f"share/{k}": f[k] for k in ("T0", "CACHE", "T1", "T2F", "T2", "cloud")})
    out["burst/on_time"], out["burst/on_time_queue_blind"] = bu["focal"]["sla_burst"], bu["abl_queue_blind"]["sla_burst"]
    out["burst/wait_p95_s"], out["burst/wait_p95_s_queue_blind"] = bu["focal"]["edge_wait_p95"], bu["abl_queue_blind"]["edge_wait_p95"]
    for k, v in load("runs/extra_ablation.json").items():
        out[f"without/{k}"] = v[0]
    for f_ in ("edge_outage", "cloud_outage", "wan_outage", "noise0.1", "noise0.2"):
        x = load(f"runs/baselines/test_steady_{f_}.json")["policies"]["focal"]
        out[f"{f_}/p_good"], out[f"{f_}/true_label_violations"] = x["p_good"], x["classifier_violations"]
    s = load("runs/sensitivity/summary.json")["aggregate"]
    out["sensitivity/runs"], out["sensitivity/focal_ahead"] = s["runs"], s["beats_all_gated"]
    for v in ("flash", "haiku", "lite", "luna"):
        x = load(f"runs/variants/{v}/baselines/test_steady.json")["policies"]["focal"]
        out[f"cloud_{v}/p_good"], out[f"cloud_{v}/cloud_usd"] = x["p_good"], x["cloud_usd"]
    e = load("runs/equity/summary.json")["very_low_connectivity"]
    for p in ("focal", "abl_no_defer"):
        out[f"equity/{p}/none_minus_mid"] = e[p]["gaps"]["none_minus_mid"][0]
    return {k: round(float(v), 4) for k, v in out.items()}


def main() -> None:
    r = collect()
    print("Normal school day, mean of 10 simulated days. P(good): requests both were scored on.\n")
    print("| Method | P(good) | No school data | FOCAL minus method [95% interval] | Cloud $/day | On time | Violations: own / true labels |")
    print("|---|---|---|---|---|---|---|")
    for p, n in NAMES.items():
        g = lambda k: r[f"{p}/{k}"]  # noqa: E731
        d = "" if p == "focal" else f"{g('focal_minus'):+.3f} [{g('ci_low'):.3f}, {g('ci_high'):.3f}]"
        print(f"| {n} | {g('p_good'):.3f} | {g('p_good_no_school_data'):.3f} | {d} | {g('cloud_usd'):.2f} | {100 * g('sla_interactive'):.0f}% | "
              f"{g('engine_violations'):.0f} / {g('classifier_violations'):.0f} |")
    print("\nOther results")
    for k, v in r.items():
        if k.split("/")[0] not in NAMES:
            print(f"  {k:44s} {v}")
    print("\nPrivacy: runs/leakage/test.txt, runs/leakage/records_quality.txt, runs/pii_compare/summary.txt")
    if "--check" in sys.argv:
        want = load("results_expected.json")
        bad = [(k, want[k], r.get(k)) for k in want if r.get(k) is None or abs(r[k] - want[k]) > 0.0005]
        for k, w, g_ in bad:
            print(f"DIFFERENT {k}: expected {w}, got {g_}")
        print(f"\n{len(want) - len(bad)} of {len(want)} numbers match results_expected.json")
        sys.exit(bool(bad))


if __name__ == "__main__":
    main()
