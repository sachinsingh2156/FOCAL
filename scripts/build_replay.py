"""Replay table for the simulator.

For every workload request and every tier it was measured on, one record with:
- the outcome: `p_good` = P(human judges Q ≥ the stakes bar) and `q_cal` = expected human Q,
  computed exactly as in scripts/fit_data.py (calibrated phi4 + rules, or ground truth);
- what the verifier decides on that answer at the fitted thresholds (configs/estimates_dev.json),
  with the router's own labels (T1 thresholds per device profile);
- the measured service: ttft_ms, total_ms, busy_s, token counts, and cloud $.

Tier keys: T1:LOW (qwen2.5:1.5b), T1:MID (qwen2.5:3b), T2F, T2, and T3 or T3R (the cloud pass
ran each cloud-eligible request through the option the policy allowed). `t0` holds the tool
answer's outcome when T0 answers the request on its own.

    python scripts/build_replay.py --split dev test
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from focal.orchestrator import CONTEXT_TASKS  # noqa: E402
from focal.quality import EXACT, JUDGED_KIND, exact_score  # noqa: E402
from focal.system import FITTED, fitted_thresholds  # noqa: E402
from focal.taxonomy import spec  # noqa: E402
from focal.tools import AnswerKey  # noqa: E402
from focal.types import Option, TierResult  # noqa: E402
from focal.understand import Understander  # noqa: E402
from focal.config import load_policy  # noqa: E402
from focal.verify import Verifier  # noqa: E402
from focal.variant import CLOUD_DIR, cloud_quality, replay_path  # noqa: E402
from scripts.fit_data import BAR, OPTION, human_calibration, p_at_least, phi4_after_overrides, tier_key  # noqa: E402
from scripts.label_agreement import to_request  # noqa: E402

W = Path("data/workload")
OUT = Path("runs/sim")


def outcome(qrow: dict, item: dict, text: str, cal) -> tuple[float | None, float | None]:
    if qrow is None or qrow.get("q") is None:
        return None, None
    bar = BAR[qrow["stakes"]]
    if qrow["kind"] == "judged" and qrow.get("verdicts") and text.strip():
        pv = phi4_after_overrides(qrow["task"], item, text, qrow["verdicts"]["phi4"])
        probs = [cal(JUDGED_KIND[qrow["task"]], i, v) for i, v in pv.items()]
        return p_at_least(probs, bar), sum(probs) / len(probs)
    return float(qrow["q"] >= bar), qrow["q"]


def build(split: str) -> Path:
    cal, _ = human_calibration()
    policy = load_policy()
    items = [json.loads(l) for l in open(W / f"{split}.jsonl")]
    roster = json.loads((W / "roster.json").read_text())
    und = Understander(policy, roster=[s["name"] for s in roster])
    ak = AnswerKey(json.loads((W / "answer_key.json").read_text()))
    verifiers = {p: Verifier(thresholds=fitted_thresholds(FITTED, p), answer_key=ak) for p in ("LOW", "MID")}
    quality = {(r["model"], r["id"]): r for r in map(json.loads, open(f"runs/quality/{split}.jsonl"))}
    measured: dict[str, dict[str, dict]] = {}
    for path in sorted(Path(f"runs/measure/{split}").glob("*.jsonl")):
        for m in map(json.loads, open(path)):
            measured.setdefault(m["id"], {})[m["model"]] = m
    cq, cr = cloud_quality(split), CLOUD_DIR / f"{split}.jsonl"
    cloud_q = {r["id"]: r for r in map(json.loads, open(cq))} if cq.exists() else {}
    cloud = {r["id"]: r for r in map(json.loads, open(cr)) if "text" in r} if cr.exists() else {}
    if not cr.exists():
        print(f"note: no cloud answers for {split} (runs/cloud/{split}.jsonl): the replay has no cloud tier")

    OUT.mkdir(parents=True, exist_ok=True)
    out = replay_path(split)
    n_opts = 0
    with open(out, "w") as f:
        for item in items:
            req = to_request(item)
            lab = und(req)
            rec: dict = {"id": item["id"], "split": split, "family": spec(lab.task).family, "t0": None, "opts": {}}
            ms = measured.get(item["id"], {})
            any_m = next(iter(ms.values()), None)
            if any_m and any_m["t0_answer"] is not None and any_m["family"] == "exact" and not any_m["hint_mode"] \
                    and any_m["router_task"] not in CONTEXT_TASKS:
                # A request the router wrongly sends to an exact tool gets a tool answer to the wrong
                # question: Q = 0 (seen on dev: a study plan read as an admin query).
                q = None if item.get("unscored") else exact_score(item, any_m["t0_answer"]) if item["gt"]["task"] in EXACT else 0.0
                bar = BAR[item["gt"]["stakes"]]
                rec["t0"] = {"q_cal": q, "p_good": None if q is None else float(q >= bar)}
            for model, m in ms.items():
                text = m["text"] if m["ok"] else ""
                p_good, q_cal = outcome(quality.get((model, item["id"])), item, text, cal)
                prof = "LOW" if model == "qwen2.5:1.5b" else "MID"
                res = TierResult(OPTION[model], text, ok=bool(m["ok"]), confidence=m["confidence"])
                v = verifiers[prof](res, lab, req, m["family"], m["hint_mode"], m["reference_from_t0"])
                rec["opts"][tier_key(model)] = {
                    "ok": bool(m["ok"] and text.strip()), "accepted": v.accept, "verifier": v.verifier,
                    "p_good": p_good, "q_cal": q_cal, "ttft_ms": m["ttft_ms"], "total_ms": m["total_ms"],
                    "busy_s": m.get("busy_s"), "in_tokens": m.get("in_tokens"), "out_tokens": m.get("out_tokens"),
                    "usd": 0.0}
            c = cloud.get(item["id"])
            if c is not None:
                p_good, q_cal = outcome(cloud_q.get(item["id"]), item, c["text"] if c["ok"] else "", cal)
                rec["opts"][c["option"]] = {
                    "ok": bool(c["ok"] and c["text"].strip()), "accepted": True, "verifier": "terminal",
                    "p_good": p_good, "q_cal": q_cal, "ttft_ms": c["ttft_ms"], "total_ms": c["total_ms"],
                    "busy_s": None, "in_tokens": c["in_tokens"], "out_tokens": c["out_tokens_incl_thought"],
                    "usd": c["usd"] or 0.0}
            n_opts += len(rec["opts"])
            f.write(json.dumps(rec) + "\n")
    print(f"wrote {out}: {len(items)} requests, {n_opts} tier records")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", nargs="+", default=["dev", "test"])
    for split in ap.parse_args().split:
        build(split)


if __name__ == "__main__":
    main()
