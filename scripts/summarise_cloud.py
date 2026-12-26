"""Summarise the Gemini cloud pilot: latency, tokens, cost, failures, and a check of the cost
formula's assumption that thought tokens are counted separately from output tokens
(total_tokens == input + output + thought). Run after scripts/cloud_pilot.py.
Run: python scripts/summarise_cloud.py [runs/cloud_pilot/dev.jsonl]
"""
from __future__ import annotations

import json
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.summarise_measure import exact_ok, pct  # noqa: E402

CACHE = Path("runs/cloud_cache")
W = Path("data/workload")


def main() -> None:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "runs/cloud_pilot/dev.jsonl")
    rows = [json.loads(l) for l in open(path)]
    items = {json.loads(l)["id"]: json.loads(l) for l in open(W / "all.jsonl")}
    blocked = [r for r in rows if "blocked" in r]
    rows = [r for r in rows if "blocked" not in r]
    ok = [r for r in rows if r["ok"]]
    print(f"n={len(rows)} ok={len(ok)} failed={len(rows) - len(ok)} blocked_by_egress={len(blocked)}")
    for opt in ("T3", "T3R", None):
        rs = [r for r in ok if opt is None or r["option"] == opt]
        if not rs:
            continue
        tt = [r["ttft_ms"] / 1000 for r in rs]; to = [r["total_ms"] / 1000 for r in rs]
        th = [r["thought_tokens"] or 0 for r in rs]; usd = [r["usd"] for r in rs]
        print(f"{opt or 'all':4s} n={len(rs):2d} | first text p50 {st.median(tt):5.2f}s p95 {pct(tt, .95):5.2f}s | "
              f"total p50 {st.median(to):5.2f}s p95 {pct(to, .95):5.2f}s | thought p50 {st.median(th):5.0f} | "
              f"$/req mean {st.mean(usd):.4f} max {max(usd):.4f} | sum ${sum(usd):.4f}")
    inter = [r for r in ok if items[r["id"]]["gt"]["latency"] == "INTERACTIVE"]
    if inter:
        print(f"INTERACTIVE: first text <= 2 s on {sum(r['ttft_ms'] <= 2000 for r in inter)}/{len(inter)}, "
              f"done <= 20 s on {sum(r['total_ms'] <= 20000 for r in inter)}/{len(inter)}")
    ex = [exact_ok(items[r["id"]], r["text"]) for r in ok]
    ex = [e for e in ex if e is not None]
    if ex:
        print(f"exact-checkable answers correct: {sum(ex)}/{len(ex)}")
    other = [r for r in rows if r.get("served_by_other_model")]
    print(f"served by another model: {len(other)}")

    # Billing assumption: are thought tokens separate from output tokens?
    sep = joint = unknown = 0
    for p in CACHE.glob("*.json"):
        d = json.loads(p.read_text())
        u = d.get("usage_raw")
        if not isinstance(u, dict) or "total_tokens" not in u or not d.get("thought"):
            unknown += 1; continue
        if u["total_tokens"] == d["in"] + d["out"] + d["thought"]:
            sep += 1
        elif u["total_tokens"] == d["in"] + d["out"]:
            joint += 1
        else:
            unknown += 1
    print(f"thought tokens separate from output (total = in + out + thought): {sep}; "
          f"included in output: {joint}; undetermined: {unknown}")
    for r in rows:
        if not r["ok"]:
            print("FAILED", r["id"], r["option"])
    for r in blocked:
        print("BLOCKED", r["id"], r["option"], r["blocked"])


if __name__ == "__main__":
    main()
