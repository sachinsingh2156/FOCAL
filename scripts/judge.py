"""Judge runner.

Sends every open-ended answer from a measurement run to each judge model, one judge loaded
at a time, at temperature 0, with a JSON schema that forces one yes/no per rubric item.
Judges are blind: they see the request, the generator's reference and the answer, never
which model wrote it. Exact, grading and transcription tasks are not judged (focal/quality.py).

Resumable: rows already in runs/judge/<split>/<judge>.jsonl are skipped.
Run: python scripts/judge.py --split dev [--judges llama3.1:8b,phi4] [--limit N]
     python scripts/judge.py --cloud runs/cloud_pilot/dev.jsonl   (cloud pilot answers)
     python scripts/judge.py --cloud runs/cloud/dev.jsonl         (full cloud pass -> cloud_dev)
"""
from __future__ import annotations

import argparse
import os
import json
import random
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal.quality import JUDGE_SYSTEM, judge_prompt, kind_of, parse_verdicts  # noqa: E402
from scripts.measure import OLLAMA, unload_others  # noqa: E402

W = Path("data/workload")
MEASURE = Path(os.environ.get("FOCAL_MEASURE_DIR", "runs/measure"))   # another measurement folder
JUDGES = [j for j in os.environ.get("FOCAL_JUDGES", "llama3.1:8b,phi4").split(",") if j]   # mistral:7b failed the negative control
# FOCAL_JUDGES=phi4: Q uses phi4 only, so the cloud-model comparison skips the second judge


_FOCAL = None


def context_for(r: dict, item: dict) -> str | None:
    """The school-tool data the model saw (CONTEXT_TASKS only), so judges see it too."""
    global _FOCAL
    from focal.orchestrator import CONTEXT_TASKS
    if "router_task" in r:                       # measured rows record what was sent
        return r.get("t0_answer") if r["router_task"] in CONTEXT_TASKS else None
    if item["gt"]["task"] not in CONTEXT_TASKS:
        return None
    if _FOCAL is None:                           # cloud rows: rebuild the same deterministic inputs
        from focal.system import build
        from scripts.label_agreement import to_request
        _FOCAL = (build(json.loads((W / "roster.json").read_text()), json.loads((W / "answer_key.json").read_text()),
                        run_dir=Path("runs/judge/_tmp"), use_cache=False), to_request)
    f, to_request = _FOCAL
    req = to_request(item)
    lab = f.understander(req)
    return f.model_inputs(req, lab)["t0_answer"] if lab.task in CONTEXT_TASKS else None


def run_name(split: str, cloud: str | None) -> str:
    """Output name for a run: the split, `cloud_pilot`, or `cloud_<split>` for the full cloud pass."""
    if not cloud:
        return split if MEASURE == Path("runs/measure") else f"{MEASURE.name}_{split}"
    if "cloud_pilot" in cloud:
        return "cloud_pilot"
    parent = Path(cloud).parent.name          # runs/cloud_flash/dev.jsonl -> cloud_flash_dev (FOCAL_CLOUD variants)
    return f"{parent}_{Path(cloud).stem}" if parent.startswith("cloud_") else f"cloud_{Path(cloud).stem}"


def answers(split: str | None, cloud: str | None) -> list[dict]:
    rows = []
    if cloud:
        for l in open(cloud):
            r = json.loads(l)
            if "blocked" not in r and "text" in r:
                rows.append({"id": r["id"], "model": r["served_model"], "tier": r["option"], "text": r["text"], "ok": r["ok"]})
    else:
        for f in sorted((MEASURE / split).glob("*.jsonl")):
            rows += [json.loads(l) for l in open(f)]
    return rows


def call(judge: str, user: str, rubric: dict[str, str]) -> tuple[str, float]:
    props = {"check": {"type": "string", "maxLength": 400}}
    props.update({k: {"type": "string", "enum": ["no", "yes"]} for k in rubric})
    schema = {"type": "object", "required": list(props), "properties": props}
    body = {"model": judge, "stream": False, "format": schema,
            "messages": [{"role": "system", "content": JUDGE_SYSTEM}, {"role": "user", "content": user}],
            "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 300, "seed": 0}}
    t = time.perf_counter()
    r = httpx.post(f"{OLLAMA}/api/chat", json=body, timeout=300)
    r.raise_for_status()
    return r.json()["message"]["content"], (time.perf_counter() - t) * 1000


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="dev")
    ap.add_argument("--cloud", default=None, help="a cloud pilot jsonl instead of a measurement split")
    ap.add_argument("--judges", default=",".join(JUDGES))
    ap.add_argument("--limit", type=int, default=0, help="judge only N random rows (pilot)")
    a = ap.parse_args()

    items = {json.loads(l)["id"]: json.loads(l) for name in ("all", "heldout") if (W / f"{name}.jsonl").exists()
             for l in open(W / f"{name}.jsonl")}
    rows = [r for r in answers(a.split, a.cloud)
            if kind_of(items[r["id"]]["gt"]["task"]) == "judged" and not items[r["id"]].get("unscored") and r["ok"] and r["text"].strip()]
    if a.limit:
        rows = random.Random(5).sample(rows, min(a.limit, len(rows)))
    out_dir = Path("runs/judge") / run_name(a.split, a.cloud)
    out_dir.mkdir(parents=True, exist_ok=True)

    for judge in a.judges.split(","):
        path = out_dir / f"{judge.replace(':', '_')}.jsonl"
        done = {json.loads(l)["key"] for l in open(path)} if path.exists() else set()
        todo = [r for r in rows if f"{r['model']}|{r['id']}" not in done]
        if os.environ.get("FOCAL_JUDGE_REVERSE"):   # a second worker on the same file starts from the end
            todo.reverse()
        gone = unload_others(judge)
        print(f"[{judge}] unloaded={gone} todo={len(todo)} of {len(rows)}", flush=True)
        t0 = time.time()
        with open(path, "a") as f:
            for i, r in enumerate(todo, 1):
                if os.environ.get("FOCAL_JUDGE_RECHECK"):   # several workers on one file: skip what another wrote
                    f.flush()
                    if f"{r['model']}|{r['id']}" in {json.loads(l)["key"] for l in open(path)}:
                        continue
                item = items[r["id"]]
                ctx = context_for(r, item)
                user, rubric = judge_prompt(item, r["text"], ctx)
                raw, ms = "", 0.0
                verdicts = None
                for attempt in range(2):           # one retry if the JSON does not parse
                    try:
                        raw, ms = call(judge, user, rubric)
                    except Exception as e:  # noqa: BLE001
                        raw = f"ERROR {type(e).__name__}: {str(e)[:150]}"
                        continue
                    verdicts = parse_verdicts(raw, rubric)
                    if verdicts is not None:
                        break
                try:
                    check = json.loads(raw).get("check") if verdicts else None
                except (json.JSONDecodeError, AttributeError):
                    check = None
                f.write(json.dumps({"key": f"{r['model']}|{r['id']}", "id": r["id"], "model": r["model"],
                                    "judge": judge, "verdicts": verdicts, "check": check, "context_given": bool(ctx),
                                    "raw": None if verdicts else raw[:300],
                                    "ms": round(ms, 1)}) + "\n")
                f.flush()
                if i % 50 == 0 or i == len(todo):
                    el = time.time() - t0
                    print(f"[{judge}] {i}/{len(todo)} {el:.0f}s ~{el / i * (len(todo) - i) / 60:.1f} min left", flush=True)


if __name__ == "__main__":
    main()
