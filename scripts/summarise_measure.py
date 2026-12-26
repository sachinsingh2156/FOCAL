"""Summarise a measurement run: per-model service-time percentiles (the simulator's inputs),
reasoning tokens, confidence, and exact-answer accuracy where a numeric reference exists.
Judged quality for other families comes from the judges (next step).
Run: python scripts/summarise_measure.py runs/measure_pilot/dev
"""
from __future__ import annotations

import json
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal import tools  # noqa: E402
from focal.verify import final_number  # noqa: E402

W = Path("data/workload")


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))] if xs else float("nan")


def exact_ok(item: dict, text: str) -> bool | None:
    ref = item["ref"]
    if item["gt"]["task"] == "arith_check" and ref.get("kind") == "numeric":
        got = final_number(text)
        want = ref.get("value", ref["answer"]).replace("x = ", "")
        return got is not None and tools.equivalent(got, want)
    if item["gt"]["task"] == "arith_check" and ref.get("kind") == "yesno":
        t = text.strip().lower()
        return t.startswith(ref["answer"]) or (ref["answer"] == "yes" and "is a solution" in t and "not" not in t)
    if item["gt"]["task"] == "mcq_check":
        t = text.lower()
        says_correct = ("correct" in t or "right" in t or t.startswith("yes")) and not ("not correct" in t or "incorrect" in t
                                                                                         or "not right" in t or t.startswith("no"))
        return says_correct == ref["correct"]
    return None


def main() -> None:
    d = Path(sys.argv[1] if len(sys.argv) > 1 else "runs/measure_pilot/dev")
    items = {json.loads(l)["id"]: json.loads(l) for l in open(W / "all.jsonl")}
    print(f"{'model':16s} {'n':>4s} {'ttft p50':>9s} {'ttft p95':>9s} {'total p50':>10s} {'total p95':>10s} "
          f"{'out tok':>8s} {'think tok':>10s} {'conf p50':>9s} {'exact acc':>10s} {'empty':>6s}")
    for f in sorted(d.glob("*.jsonl")):
        rows = [json.loads(l) for l in open(f)]
        if not rows:
            continue
        ttft = [r["ttft_ms"] / 1000 for r in rows]
        tot = [r["total_ms"] / 1000 for r in rows]
        conf = [r["confidence"] for r in rows if r["confidence"] is not None]
        ex = [exact_ok(items[r["id"]], r["text"]) for r in rows]
        ex = [e for e in ex if e is not None]
        print(f"{rows[0]['model']:16s} {len(rows):4d} {st.median(ttft):9.2f} {pct(ttft, .95):9.2f} {st.median(tot):10.2f} "
              f"{pct(tot, .95):10.2f} {st.median([r['out_tokens'] for r in rows]):8.0f} "
              f"{st.median([r.get('think_tokens', 0) for r in rows]):10.0f} {st.median(conf) if conf else float('nan'):9.3f} "
              f"{(sum(ex) / len(ex)) if ex else float('nan'):10.2f} {sum(not r['ok'] for r in rows):6d}")
        by_task: dict[str, list[float]] = {}
        for r in rows:
            by_task.setdefault(items[r["id"]]["gt"]["task"], []).append(r["total_ms"] / 1000)
        slow = sorted(((st.median(v), k) for k, v in by_task.items()), reverse=True)[:3]
        print(f"    slowest tasks (median s): " + ", ".join(f"{k} {v:.1f}" for v, k in slow))


if __name__ == "__main__":
    main()
