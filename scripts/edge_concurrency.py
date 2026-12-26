"""Edge throughput under concurrent requests.

The simulator gives the edge `slots` parallel slots, each at the single-stream speed measured
with one request at a time. This measures what
actually happens on the M4 Pro: the same 16 dev requests sent 1, 2 and 4 at a time to each
edge model through Ollama, as FOCAL would send them (its system prompt and user prompt).

Per concurrency level it reports the median per-request time to done, the slowdown against
one at a time (per-stream speed = 1 / slowdown), and aggregate output tokens per second.

    python scripts/edge_concurrency.py   → runs/edge_bench/concurrency.{json,txt}
"""
from __future__ import annotations

import json
import statistics as st
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from focal.system import build  # noqa: E402
from scripts.label_agreement import to_request  # noqa: E402

W = Path("data/workload")
OUT = Path("runs/edge_bench")
MODELS = ("gemma3:12b", "qwen3:30b-a3b")
LEVELS = (1, 2, 4)
N = 16
MAX_TOKENS = 400
OLLAMA = "http://localhost:11434"


def one(model: str, system: str, user: str) -> dict:
    body = {"model": model, "stream": False, "think": True if model.startswith("qwen3") else None,   # as FOCAL calls it (focal/tiers.py)
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "options": {"temperature": 0, "num_predict": MAX_TOKENS, "seed": 0}}
    body = {k: v for k, v in body.items() if v is not None}
    t = time.perf_counter()
    r = httpx.post(f"{OLLAMA}/api/chat", json=body, timeout=600)
    r.raise_for_status()
    j = r.json()
    return {"total_s": time.perf_counter() - t, "out_tokens": j.get("eval_count", 0)}


def main() -> None:
    roster = json.loads((W / "roster.json").read_text())
    f = build(roster, json.loads((W / "answer_key.json").read_text()), run_dir=Path("runs/sim/_tmp"), use_cache=False)
    items = [json.loads(l) for l in open(W / "dev.jsonl")]
    pick, seen = [], set()
    for it in items:               # one or two per task, skipping tasks that never reach a model
        t = it["gt"]["task"]
        if t in ("wellbeing", "iep_notes") or sum(p["gt"]["task"] == t for p in pick) >= 1:
            continue
        pick.append(it)
        if len(pick) == N:
            break
    prompts = []
    for it in pick:
        req = to_request(it)
        mi = f.model_inputs(req, f.understander(req))
        prompts.append((mi["system"], mi["user"]))
    res: dict = {"n_requests": len(prompts), "max_tokens": MAX_TOKENS, "models": {}}
    lines = [f"Edge concurrency on this machine: {len(prompts)} dev requests per level, max {MAX_TOKENS} output tokens", ""]
    for m in MODELS:
        one(m, *prompts[0])        # load the model
        res["models"][m] = {}
        for c in LEVELS:
            t0 = time.perf_counter()
            with ThreadPoolExecutor(c) as ex:
                rows = list(ex.map(lambda p: one(m, *p), prompts))
            wall = time.perf_counter() - t0
            res["models"][m][c] = {"median_total_s": st.median(r["total_s"] for r in rows),
                                   "mean_total_s": st.mean(r["total_s"] for r in rows),
                                   "wall_s": wall, "tokens_per_s": sum(r["out_tokens"] for r in rows) / wall}
        base = res["models"][m][1]["median_total_s"]
        for c in LEVELS:
            r = res["models"][m][c]
            r["slowdown"] = r["median_total_s"] / base
            lines.append(f"{m:16s} concurrency {c}: median done {r['median_total_s']:.1f} s, slowdown ×{r['slowdown']:.2f} "
                         f"(per-stream speed {1 / r['slowdown']:.2f}), aggregate {r['tokens_per_s']:.1f} tok/s, wall {r['wall_s']:.0f} s")
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "concurrency.json").write_text(json.dumps(res, indent=1))
    (OUT / "concurrency.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
