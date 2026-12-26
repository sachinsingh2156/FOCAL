"""Fit the planner's estimates on the dev split.

Labels come from scripts/fit_data.py: p_good = P(a human would judge the answer good enough),
from calibrated phi4 verdicts (judged tasks) or exact ground truth (other tasks).

Fitted per tier × router family (T1 split by device profile, LOW = qwen2.5:1.5b,
MID = qwen2.5:3b), with shrinkage toward the tier's pooled value:
- success curve p_k(d) = sigmoid(a − b·d) on the understander's difficulty d, soft-label
  logistic regression with b ≥ 0 (harder must not be easier) and an L2 pull of a toward the
  tier's pooled logit;
- verifier thresholds on log-prob confidence: the threshold maximising Youden's J
  (1 − α − β); kept at the default when the cell has < 15 rows or J < 0.10;
- α (false accept) and β (false reject) at those thresholds;
- q_good / q_bad: expected human Q of answers that do / do not meet the bar;
- fail discount: P(j good | k failed) / P(j good) for local cascades k → j, within family.

Cloud tiers (T3, T3R): fitted the same way from the full cloud pass on dev (runs/cloud/dev.jsonl,
scored as runs/quality/cloud_dev.jsonl), as terminal tiers (α = β = 0), with their median
latencies. Without the full pass they are PROVISIONAL: the 20-request pilot's per-family rates,
shrunk (pseudo-count 4) toward the best local tier's rate for that family.

Everything is fitted on dev; test is used only for the evaluation printed at the end.
Writes configs/estimates_dev.json.
Run: python scripts/fit_estimates.py
"""
from __future__ import annotations

import collections
import json
import math
import statistics as st
import sys
from datetime import date
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal.planner import Estimates, TierEstimate, fit_latency_cells, fit_latency_samples  # noqa: E402
from focal.quality import JUDGED_KIND  # noqa: E402
from focal.taxonomy import spec  # noqa: E402
from focal.types import Option  # noqa: E402
from focal.verify import DEFAULT_THRESHOLDS  # noqa: E402
from scripts.fit_data import BAR, build_rows, human_calibration, p_at_least, phi4_after_overrides  # noqa: E402

LOCAL = ["T1:LOW", "T1:MID", "T2F", "T2"]
CASCADES = [("T1:LOW", "T2F"), ("T1:LOW", "T2"), ("T1:MID", "T2F"), ("T1:MID", "T2"), ("T2F", "T2")]
SHRINK = 5.0          # pseudo-rows pulling a cell's α, β, q_good, q_bad toward its tier
MIN_TH_ROWS, MIN_J = 15, 0.10
from focal.variant import CLOUD_DIR, FITTED, cloud_quality  # noqa: E402
OUT = FITTED


def sig(x: float) -> float:
    return 1 / (1 + math.exp(-x))


def logit(p: float) -> float:
    p = min(max(p, 1e-3), 1 - 1e-3)
    return math.log(p / (1 - p))


def fit_logistic(rows: list[dict], a0: float, lam_a: float = 2.0, lam_b: float = 1.0) -> tuple[float, float]:
    """Soft-label logistic p = sigmoid(a − b·d), b ≥ 0, penalties lam_a·(a − a0)² + lam_b·b² (in rows)."""
    a, b, n = a0, 0.0, len(rows)
    for _ in range(3000):
        ga = 2 * lam_a * (a - a0)
        gb = 2 * lam_b * b
        for r in rows:
            err = sig(a - b * r["difficulty"]) - r["p_good"]
            ga += err
            gb += -err * r["difficulty"]
        a -= 1.0 * ga / (n + lam_a)
        b = max(0.0, b - 1.0 * gb / (n + lam_b))
    return a, b


def soft_rates(rows: list[dict], acc_key: str = "acc") -> tuple[float, float, float, float]:
    """(Σ bad, Σ bad·accepted, Σ good, Σ good·rejected) with soft labels."""
    nb = sum(1 - r["p_good"] for r in rows)
    fa = sum((1 - r["p_good"]) * r[acc_key] for r in rows)
    ng = sum(r["p_good"] for r in rows)
    fr = sum(r["p_good"] * (not r[acc_key]) for r in rows)
    return nb, fa, ng, fr


def shrunk(num: float, den: float, prior: float, m: float = SHRINK) -> float:
    return (num + m * prior) / (den + m)


def fit_threshold(rows: list[dict], default: float) -> tuple[float, float, str]:
    conf = [r for r in rows if r["verifier"] == "confidence" and r["confidence"] is not None]
    if len(conf) < MIN_TH_ROWS:
        return default, float("nan"), "default (too few rows)"
    nb = sum(1 - r["p_good"] for r in conf)
    ng = sum(r["p_good"] for r in conf)
    if nb < 1 or ng < 1:
        return default, float("nan"), "default (no good or no bad answers)"
    best = (-1.0, default)
    for th in sorted({0.0, 1.01, *(round(r["confidence"], 4) for r in conf)}):
        fa = sum((1 - r["p_good"]) for r in conf if r["confidence"] >= th) / nb
        fr = sum(r["p_good"] for r in conf if r["confidence"] < th) / ng
        j = 1 - fa - fr
        if j > best[0] + 1e-9:
            best = (j, th)
    if best[0] < MIN_J:
        return default, best[0], f"default (J {best[0]:.2f} < {MIN_J})"
    return best[1], best[0], "fitted"


def measured_times() -> dict[str, list[tuple[float, float]]]:
    """Dev service times per tier × planner family × router task: edge models measured alone on the Mac (the
    one-GPU edge stand-in) and the full cloud pass (T3 and T3R pooled: same model)."""
    times: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    router_task: dict[str, str] = {}
    for model, tk in (("gemma3:12b", "T2F"), ("qwen3:30b-a3b", "T2")):
        for m in map(json.loads, open(f"runs/measure/dev/{model.replace(':', '_')}.jsonl")):
            router_task[m["id"]] = m["router_task"]
            if m["ok"] and m["total_ms"]:
                rt = m["router_task"]
                times[f"{tk}|{spec(rt).family}|{rt}"].append((m["ttft_ms"] / 1000, m["total_ms"] / 1000))
    # Keyed by the router's family and task, as the planner looks them up (the cloud file's
    # `task` is the ground-truth task). Requests the router calls "unknown" (mostly long
    # documents) get their own cell instead of stretching the explanation cell.
    for c in map(json.loads, open(CLOUD_DIR / "dev.jsonl")):
        if c.get("ok") and c.get("total_ms"):
            rt = router_task.get(c["id"], c["task"])
            times[f"T3|{spec(rt).family}|{rt}"].append((c["ttft_ms"] / 1000, c["total_ms"] / 1000))
    return times


def cloud_rows(cal, split: str = "dev") -> tuple[list[dict], str]:
    """Calibrated labels for cloud answers: the full cloud pass if scored, else the pilot."""
    from focal.understand import difficulty
    items = {json.loads(l)["id"]: json.loads(l) for l in open("data/workload/all.jsonl")}
    full = cloud_quality(split)
    src, qpath = (CLOUD_DIR / f"{split}.jsonl", full) if full.exists() else \
        (Path("runs/cloud_pilot/dev.jsonl"), Path("runs/quality/cloud_pilot.jsonl"))
    raw = {r["id"]: r for r in map(json.loads, open(src)) if "text" in r}
    out = []
    for q in map(json.loads, open(qpath)):
        if q.get("q") is None:
            continue
        r = raw[q["id"]]
        bar = BAR[q["stakes"]]
        if q["kind"] == "judged" and q.get("verdicts"):
            pv = phi4_after_overrides(q["task"], items[q["id"]], r["text"], q["verdicts"]["phi4"])
            probs = [cal(JUDGED_KIND[q["task"]], i, v) for i, v in pv.items()]
            pg, qc = p_at_least(probs, bar), sum(probs) / len(probs)
        else:
            pg, qc = float(q["q"] >= bar), q["q"]
        out.append({"id": q["id"], "tier": q["tier"], "family": spec(q["task"]).family, "task": q["task"],
                    "p_good": pg, "q_cal": qc, "difficulty": difficulty(q["task"], items[q["id"]]["text"]),
                    "ttft_ms": r.get("ttft_ms"), "total_ms": r.get("total_ms"), "ok": r.get("ok")})
    return out, ("full" if full.exists() else "pilot")


def main() -> None:
    cal, cal_info = human_calibration()
    dev = build_rows("dev", cal)
    test = build_rows("test", cal)
    print(f"rows: dev {len(dev)}, test {len(test)} (calibration: {cal_info['answers']} audited answers, {cal_info['marks']} marks)")
    prior = Estimates()

    est: dict[str, dict[str, Any]] = {}
    thresholds: dict[str, dict[str, float]] = collections.defaultdict(dict)
    th_notes: dict[str, str] = {}
    fams = sorted({r["family"] for r in dev})
    for tk in LOCAL:
        opt = Option.T1 if tk.startswith("T1") else Option(tk)
        pr = prior.tiers[opt]
        rt = [r for r in dev if r["tier"] == tk]
        # thresholds first (they define acceptance for α, β)
        for fam in fams:
            rs = [r for r in rt if r["family"] == fam]
            default = DEFAULT_THRESHOLDS.get((opt, fam), 0.7)
            th, j, note = fit_threshold(rs, default)
            thresholds[tk][fam] = th
            th_notes[f"{tk}|{fam}"] = f"{note}; J={j:.2f}" if j == j else note
        for r in rt:
            r["acc"] = (r["confidence"] is not None and r["confidence"] >= thresholds[tk][r["family"]]) \
                if r["verifier"] == "confidence" else r["accepted"]
        a_t, b_t = fit_logistic(rt, logit(st.mean(r["p_good"] for r in rt)))
        nb, fa, ng, fr = soft_rates(rt)
        tier_alpha, tier_beta = shrunk(fa, nb, pr.alpha), shrunk(fr, ng, pr.beta)
        qg_t = shrunk(sum(r["p_good"] * r["q_cal"] for r in rt), ng, pr.q_good)
        qb_t = shrunk(sum((1 - r["p_good"]) * r["q_cal"] for r in rt), nb, pr.q_bad)
        est[f"{tk}|*"] = {"a": a_t, "b": b_t, "alpha": tier_alpha, "beta": tier_beta, "q_good": qg_t, "q_bad": qb_t,
                          "n": len(rt), "p_mean": st.mean(r["p_good"] for r in rt)}
        for fam in fams:
            rs = [r for r in rt if r["family"] == fam]
            if not rs:
                continue
            a, b = fit_logistic(rs, a_t)
            nb, fa, ng, fr = soft_rates(rs)
            est[f"{tk}|{fam}"] = {"a": a, "b": b, "alpha": shrunk(fa, nb, tier_alpha), "beta": shrunk(fr, ng, tier_beta),
                                  "q_good": shrunk(sum(r["p_good"] * r["q_cal"] for r in rs), ng, qg_t),
                                  "q_bad": shrunk(sum((1 - r["p_good"]) * r["q_cal"] for r in rs), nb, qb_t),
                                  "n": len(rs), "p_mean": st.mean(r["p_good"] for r in rs)}

    # Fail discount, within family: P(j good | k failed) / P(j good).
    by = {(r["tier"], r["id"]): r for r in dev}
    pairs, num, den = {}, 0.0, 0.0
    for k, j in CASCADES:
        ratios_w = []
        for fam in fams:
            ids = [i for (t, i), r in by.items() if t == k and r["family"] == fam and (j, i) in by]
            if len(ids) < 10:
                continue
            fail = sum(1 - by[(k, i)]["p_good"] for i in ids)
            pj = st.mean(by[(j, i)]["p_good"] for i in ids)
            if fail < 1 or pj < 0.02:
                continue
            pj_fail = sum((1 - by[(k, i)]["p_good"]) * by[(j, i)]["p_good"] for i in ids) / fail
            ratios_w.append((pj_fail / pj, fail))
        if ratios_w:
            r = sum(x * w for x, w in ratios_w) / sum(w for _, w in ratios_w)
            pairs[f"{k}->{j}"] = round(r, 3)
            num += sum(x * w for x, w in ratios_w); den += sum(w for _, w in ratios_w)
    fail_discount = min(1.0, num / den) if den else prior.fail_discount

    # Cloud: the full cloud pass on dev when scored (fitted like the local tiers, terminal tier so
    # α = β = 0); otherwise PROVISIONAL pilot rates shrunk toward the best local tier.
    crow, csrc = cloud_rows(cal, "dev")
    lat = {}
    for ck in ("T3", "T3R"):
        pr = prior.tiers[Option(ck)]
        cr = [r for r in crow if r["tier"] == ck] if csrc == "full" else [r for r in crow if r["tier"] in ("T3", "T3R")]
        if csrc == "full":
            a_t, b_t = fit_logistic(cr, logit(st.mean(r["p_good"] for r in cr)))
            ng = sum(r["p_good"] for r in cr); nb = len(cr) - ng
            qg_t = shrunk(sum(r["p_good"] * r["q_cal"] for r in cr), ng, pr.q_good)
            qb_t = shrunk(sum((1 - r["p_good"]) * r["q_cal"] for r in cr), nb, pr.q_bad)
            est[f"{ck}|*"] = {"a": a_t, "b": b_t, "alpha": 0.0, "beta": 0.0, "q_good": qg_t, "q_bad": qb_t,
                              "n": len(cr), "p_mean": st.mean(r["p_good"] for r in cr)}
            for fam in fams:
                rs = [r for r in cr if r["family"] == fam]
                if not rs:
                    continue
                a, b = fit_logistic(rs, a_t)
                ng = sum(r["p_good"] for r in rs); nb = len(rs) - ng
                est[f"{ck}|{fam}"] = {"a": a, "b": b, "alpha": 0.0, "beta": 0.0,
                                      "q_good": shrunk(sum(r["p_good"] * r["q_cal"] for r in rs), ng, qg_t),
                                      "q_bad": shrunk(sum((1 - r["p_good"]) * r["q_cal"] for r in rs), nb, qb_t),
                                      "n": len(rs), "p_mean": st.mean(r["p_good"] for r in rs)}
            live = [r for r in cr if r["ok"] and r["ttft_ms"]]
            lat[ck] = (round(st.median(r["ttft_ms"] for r in live) / 1000, 2), round(st.median(r["total_ms"] for r in live) / 1000, 2))
            continue
        for fam in fams:
            best_local = max(est[f"{tk}|{fam}"]["p_mean"] for tk in LOCAL if f"{tk}|{fam}" in est)
            rs = [r for r in cr if r["family"] == fam]
            p = (sum(r["p_good"] for r in rs) + 4 * best_local) / (len(rs) + 4)
            est[f"{ck}|{fam}"] = {"a": logit(p), "b": 0.0, "alpha": 0.0, "beta": 0.0,
                                  "q_good": pr.q_good, "q_bad": pr.q_bad, "n": len(rs), "p_mean": p, "provisional": True}
        p_all = st.mean(est[f"{ck}|{fam}"]["p_mean"] for fam in fams)
        est[f"{ck}|*"] = {"a": logit(p_all), "b": 0.0, "alpha": 0.0, "beta": 0.0, "q_good": pr.q_good,
                          "q_bad": pr.q_bad, "n": len(cr), "p_mean": p_all, "provisional": True}

    # Cloud money per call: mean billed $ of the dev cloud answers by family, pooled over T3 and
    # T3R (same model; redaction changes the prompt little), else the pooled mean. Replaces the
    # flat $0.03 prior, which overstated a short exact answer about five times.
    usd_by: dict[str, list[float]] = collections.defaultdict(list)
    for c in map(json.loads, open(CLOUD_DIR / "dev.jsonl")):
        if c.get("ok") and c.get("usd") is not None:
            usd_by[spec(c["task"]).family].append(c["usd"]); usd_by["*"].append(c["usd"])
    for key, cell in est.items():
        tier, fam = key.split("|")
        if tier in ("T3", "T3R"):
            cell["usd"] = round(st.mean(usd_by.get(fam) or usd_by["*"]), 5)

    # Edge latency: medians of every measured dev answer (model alone on the Mac, the one-GPU
    # edge stand-in). The simulator rescales them for a slower edge profile.
    for model, ek in (("gemma3:12b", "T2F"), ("qwen3:30b-a3b", "T2")):
        ms = [m for m in map(json.loads, open(f"runs/measure/dev/{model.replace(':', '_')}.jsonl")) if m["ok"]]
        lat[ek] = (round(st.median(m["ttft_ms"] for m in ms) / 1000, 2), round(st.median(m["total_ms"] for m in ms) / 1000, 2))

    if csrc == "full":   # same model: a family the policy only sends to one cloud tier borrows that tier's cell
        for ck, other in (("T3", "T3R"), ("T3R", "T3")):
            for fam in fams:
                if f"{ck}|{fam}" not in est and f"{other}|{fam}" in est:
                    est[f"{ck}|{fam}"] = {**est[f"{other}|{fam}"], "borrowed_from": other}

    out = {"fitted_on": "dev", "date": str(date.today()), "label": "P(human judges Q >= stakes bar), calibrated phi4 + rules",
           "calibration": {k: v for k, v in cal_info.items() if k != "table"}, "calibration_table": cal_info["table"],
           "fail_discount": round(fail_discount, 3), "fail_discount_pairs": pairs,
           "cloud_source": csrc, "lat": lat, "lat_cells": fit_latency_cells(measured_times()),
           "lat_samples": fit_latency_samples(measured_times()),
           "estimates": {k: {kk: (round(vv, 4) if isinstance(vv, float) else vv) for kk, vv in v.items()} for k, v in est.items()},
           "thresholds": {k: {f: round(t, 4) for f, t in v.items()} for k, v in thresholds.items()},
           "threshold_notes": th_notes}
    OUT.write_text(json.dumps(out, indent=1))
    print(f"wrote {OUT}")
    report(out, dev, test)


def report(out: dict, dev: list[dict], test: list[dict]) -> None:
    fitted = Estimates.load(OUT)
    prior = Estimates()
    print(f"\nfail discount {out['fail_discount']} (prior 0.7); pairs {out['fail_discount_pairs']}")
    print(f"\n{'cell':22s} {'n':>4s} {'P(good)':>7s} {'b':>5s} {'α':>5s} {'β':>5s} {'q_good':>6s} {'q_bad':>6s}  threshold")
    for k, v in out["estimates"].items():
        tk, fam = k.split("|")
        th = out["thresholds"].get(tk, {}).get(fam, "")
        print(f"{k:22s} {v['n']:4d} {v['p_mean']:7.2f} {v['b']:5.2f} {v['alpha']:5.2f} {v['beta']:5.2f} {v['q_good']:6.2f} {v['q_bad']:6.2f}  "
              f"{th} {out['threshold_notes'].get(k, '')}{' PROVISIONAL' if v.get('provisional') else ''}"
              f"{' (from ' + v['borrowed_from'] + ')' if v.get('borrowed_from') else ''}")

    # Out-of-sample evaluation on test: success predictions and verifier error rates.
    print("\nTEST (not used for fitting): success-probability predictions vs labels")
    print(f"{'tier':8s} {'n':>5s} {'mean label':>10s} {'pred fitted':>11s} {'pred prior':>10s} {'Brier fitted':>12s} {'Brier prior':>11s} {'Brier const':>11s}")
    for tk in LOCAL:
        rs = [r for r in test if r["tier"] == tk]
        prof = tk.split(":")[1] if ":" in tk else "MID"
        opt = Option.T1 if tk.startswith("T1") else Option(tk)
        pf = [fitted.p(opt, r["difficulty"], r["family"], prof) for r in rs]
        pp = [prior.p(opt, r["difficulty"]) for r in rs]
        y = [r["p_good"] for r in rs]
        dev_mean = st.mean(r["p_good"] for r in dev if r["tier"] == tk)
        brier = lambda p: st.mean((a - b) ** 2 for a, b in zip(p, y))  # noqa: E731
        print(f"{tk:8s} {len(rs):5d} {st.mean(y):10.2f} {st.mean(pf):11.2f} {st.mean(pp):10.2f} {brier(pf):12.3f} {brier(pp):11.3f} {brier([dev_mean] * len(y)):11.3f}")
    print("\nTEST: verifier error rates at the fitted thresholds (dev → test)")
    for tk in LOCAL:
        for split, rows in (("dev", dev), ("test", test)):
            rs = [r for r in rows if r["tier"] == tk]
            for r in rs:
                th = out["thresholds"][tk].get(r["family"], 0.7)
                r["acc"] = (r["confidence"] is not None and r["confidence"] >= th) if r["verifier"] == "confidence" else r["accepted"]
            nb, fa, ng, fr = soft_rates(rs)
            print(f"  {tk:7s} {split:4s} α {fa / nb:.2f}  β {fr / ng:.2f}  accept rate {st.mean(r['acc'] for r in rs):.2f}")
    report_cloud_test(out, fitted, prior)


def report_cloud_test(out: dict, fitted: Estimates, prior: Estimates) -> None:
    """Out-of-sample check of the cloud cells (fitted on dev) against the scored test cloud pass."""
    if out.get("cloud_source") != "full" or not cloud_quality("test").exists():
        print("\nTEST cloud: no scored test cloud pass yet")
        return
    cal, _ = human_calibration()
    test, _ = cloud_rows(cal, "test")
    dev, _ = cloud_rows(cal, "dev")
    brier = lambda p, y: st.mean((a - b) ** 2 for a, b in zip(p, y))  # noqa: E731
    print("\nTEST (not used for fitting): cloud success-probability predictions vs labels")
    print(f"{'cell':24s} {'n':>4s} {'mean label':>10s} {'pred fitted':>11s} {'pred prior':>10s} {'Brier fitted':>12s} {'Brier prior':>11s} {'Brier const':>11s}")
    fams = sorted({r["family"] for r in test})
    for ck in ("T3", "T3R"):
        for fam in [None] + fams:
            rs = [r for r in test if r["tier"] == ck and (fam is None or r["family"] == fam)]
            if not rs:
                continue
            y = [r["p_good"] for r in rs]
            pf = [fitted.p(Option(ck), r["difficulty"], r["family"]) for r in rs]
            pp = [prior.p(Option(ck), r["difficulty"]) for r in rs]
            dv = [r["p_good"] for r in dev if r["tier"] == ck and (fam is None or r["family"] == fam)]
            const = st.mean(dv) if dv else st.mean(r["p_good"] for r in dev if r["tier"] == ck)
            print(f"{ck + '|' + (fam or '*'):24s} {len(rs):4d} {st.mean(y):10.2f} {st.mean(pf):11.2f} {st.mean(pp):10.2f} "
                  f"{brier(pf, y):12.3f} {brier(pp, y):11.3f} {brier([const] * len(y), y):11.3f}")
    print("\nTEST: cloud latency medians (s), first text / done, dev → test")
    for ck in ("T3", "T3R"):
        live = [r for r in test if r["tier"] == ck and r["ok"] and r["ttft_ms"]]
        if live:
            print(f"  {ck:4s} dev {out['lat'].get(ck)}  test ({st.median(r['ttft_ms'] for r in live) / 1000:.2f}, "
                  f"{st.median(r['total_ms'] for r in live) / 1000:.2f})  n={len(live)}")


if __name__ == "__main__":
    main()
