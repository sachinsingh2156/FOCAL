"""Measurement runner.

Runs each local tier model ALONE (other Ollama models are unloaded first) on every request
of a split, with the exact prompt FOCAL would send, and records the output plus measured
service times: load, prompt, time to first visible token, total, tokens, reasoning tokens,
log-prob confidence and busy seconds. These feed the judges (quality Q), the estimate fitting
and the discrete-event simulator. The cloud tier is measured separately (it costs money).

Resumable: rows already in runs/measure/<split>/<model>.jsonl are skipped.
Run: python scripts/measure.py --split dev [--models qwen2.5:3b,...] [--limit N]
"""
from __future__ import annotations

import argparse
import os
import collections
import json
import random
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal.system import build  # noqa: E402
from focal.tiers import OllamaClient  # noqa: E402
from focal.types import Option  # noqa: E402
from scripts.label_agreement import to_request  # noqa: E402

W = Path("data/workload")
MODELS = {"qwen2.5:1.5b": Option.T1, "qwen2.5:3b": Option.T1, "gemma3:12b": Option.T2F, "qwen3:30b-a3b": Option.T2,
          "qwen3.8:27b": Option.T2}   # comparison only: strongest Qwen3.8 that fits in 64 GB
MAX_TOKENS = {"exact": 400, "explanation": 400, "hint": 120, "writing": 450, "grading": 200,
              "generation": 700, "study_plan": 600, "transcription": 400}
OLLAMA = os.environ.get("FOCAL_OLLAMA", "http://localhost:11434")   # FOCAL_OLLAMA: e.g. a second server for extra judge workers


def unload_others(keep: str) -> list[str]:
    """Ensure the model runs alone: unload every other resident model."""
    ps = httpx.get(f"{OLLAMA}/api/ps", timeout=30).json().get("models", [])
    gone = []
    for m in ps:
        if m["name"] != keep:
            httpx.post(f"{OLLAMA}/api/generate", json={"model": m["name"], "keep_alive": 0}, timeout=60)
            gone.append(m["name"])
    return gone


def sample(items: list[dict], k: int, seed: int = 5) -> list[dict]:
    """Stratified sample across tasks for pilots."""
    by = collections.defaultdict(list)
    for it in items:
        by[it["gt"]["task"]].append(it)
    rnd = random.Random(seed)
    out, i = [], 0
    pools = {t: rnd.sample(v, len(v)) for t, v in sorted(by.items())}
    while len(out) < k and any(pools.values()):
        for t in sorted(pools):
            if pools[t] and len(out) < k:
                out.append(pools[t].pop())
        i += 1
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="dev")
    ap.add_argument("--models", default=",".join(MODELS))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", default="runs/measure")
    a = ap.parse_args()
    if a.split == "test":
        print("note: measuring the test split (allowed: this records outputs, it does not tune anything)")
    roster = json.loads((W / "roster.json").read_text())
    answers = json.loads((W / "answer_key.json").read_text())
    focal = build(roster, answers, run_dir=Path(a.out) / "focal_tmp", use_cache=False)
    items = [json.loads(l) for l in open(W / f"{a.split}.jsonl")]
    if a.limit:
        items = sample(items, a.limit)
    out_dir = Path(a.out) / a.split
    out_dir.mkdir(parents=True, exist_ok=True)

    # Prompts are model-independent: build once.
    prepared = []
    for it in items:
        req = to_request(it)
        L = focal.understander(req)
        if L.safeguarding:
            continue                      # never sent to a model by design
        mi = focal.model_inputs(req, L)
        prepared.append((it, L, mi))
    print(f"split={a.split} items={len(items)} to_measure={len(prepared)} (safeguarding skipped: {len(items) - len(prepared)})",
          flush=True)

    for model in a.models.split(","):
        path = out_dir / f"{model.replace(':', '_')}.jsonl"
        done = {json.loads(l)["id"] for l in open(path)} if path.exists() else set()
        todo = [p for p in prepared if p[0]["id"] not in done]
        gone = unload_others(model)
        client = OllamaClient(model, MODELS[model])
        warm = client("You are helpful.", "Say OK.", max_tokens=5)        # load the model; not recorded as a row
        print(f"[{model}] unloaded={gone} warm_load_ms={warm.meta.get('load_ms', 0):.0f} todo={len(todo)}", flush=True)
        t0 = time.time()
        with open(path, "a") as f:
            for n, (it, L, mi) in enumerate(todo, 1):
                res = client(mi["system"], mi["user"], max_tokens=MAX_TOKENS.get("hint" if mi["hint_mode"] else mi["family"], 400))
                row = {"id": it["id"], "split": a.split, "model": model, "tier": MODELS[model].value,
                       "router_task": L.task, "family": mi["family"], "hint_mode": mi["hint_mode"],
                       "reference_from_t0": mi["reference"], "t0_answer": mi["t0_answer"],
                       "text": res.text, "ok": res.ok, "confidence": res.confidence,
                       "ttft_ms": round(res.ttft_ms, 1), "total_ms": round(res.total_ms, 1),
                       "in_tokens": res.in_tokens, "out_tokens": res.out_tokens,
                       **{k: (round(v, 2) if isinstance(v, float) else v) for k, v in res.meta.items()},
                       "t": time.time()}
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
                f.flush()
                if n % 10 == 0 or n == len(todo):
                    el = time.time() - t0
                    print(f"[{model}] {n}/{len(todo)} {el:.0f}s ~{el / n * (len(todo) - n) / 60:.1f} min left", flush=True)


if __name__ == "__main__":
    main()
