"""Gemini cloud pilot: a small, capped, paid run on dev requests.

Checks, before any full cloud pass: the model id is served, the streaming fields parse,
first-token and total latency, thinking-token counts, and the cost formula's assumptions
(raw usage is stored for comparison with the billing console).

Every request goes the production way: classifier labels -> policy engine -> egress guard
(policy re-check, T3R redaction, hard scrub) -> Gemini. Only synthetic workload items are sent.
Items whose ground truth forbids the cloud are skipped too, so a classifier miss cannot send
them. Spending stops at --cap_usd (estimated by CloudClient.cost).

Run: python scripts/cloud_pilot.py --n 20 --cap_usd 2.0
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal.config import load_costs  # noqa: E402
from focal.egress import EgressBlocked  # noqa: E402
from focal.policy import decide  # noqa: E402
from focal.system import T3_MODEL, build  # noqa: E402
from focal.tiers import CloudClient  # noqa: E402
from focal.types import Option, SystemState  # noqa: E402
from scripts.label_agreement import to_request  # noqa: E402

W = Path("data/workload")
# Visible-answer budget per family plus room for thinking (Gemini counts thinking in
# max_output_tokens). Fixed, because it is part of the response-cache key.
ANSWER_TOKENS = {"exact": 400, "explanation": 400, "hint": 120, "writing": 450, "grading": 200,
                 "generation": 700, "study_plan": 600, "transcription": 400}
THINK_ROOM = 4096
CLOUD_CACHE = Path("runs/cloud_cache")


def gt_allows_cloud(item: dict) -> bool:
    gt = item["gt"]
    return not gt["safeguarding"] and not gt["identity_coupled"] and gt["data_class"] != "SENSITIVE"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--cap_usd", type=float, default=2.0)
    ap.add_argument("--effort", default="medium")
    ap.add_argument("--out", default="runs/cloud_pilot/dev.jsonl")
    a = ap.parse_args()

    focal = build(json.loads((W / "roster.json").read_text()), json.loads((W / "answer_key.json").read_text()),
                  run_dir=Path("runs/cloud_pilot"), use_cache=False)
    pr = load_costs()["cloud"][T3_MODEL]
    clients = {o: CloudClient(T3_MODEL, o, effort=a.effort, cache_dir=CLOUD_CACHE, allow_spend=True,
                              price_in=pr["in_per_mtok"], price_out=pr["out_per_mtok"],
                              price_cache_read=pr["cache_read_per_mtok"]) for o in (Option.T3, Option.T3R)}

    items = [json.loads(l) for l in open(W / "dev.jsonl")]
    rnd = random.Random(11)
    rnd.shuffle(items)
    # Pick by the option the live policy engine would allow, roughly 60% raw T3 and 40% T3R.
    want = {Option.T3: round(a.n * 0.6), Option.T3R: a.n - round(a.n * 0.6)}
    chosen, seen_tasks = [], {Option.T3: set(), Option.T3R: set()}
    for second_pass in (False, True):
        for it in items:
            if len(chosen) >= a.n or not gt_allows_cloud(it) or any(c[0]["id"] == it["id"] for c in chosen):
                continue
            req = to_request(it)
            lab = focal.understander(req)
            allowed = decide(lab, req, SystemState(), focal.policy).allowed
            opt = Option.T3 if Option.T3 in allowed else Option.T3R if Option.T3R in allowed else None
            if opt is None or want[opt] <= 0:
                continue
            if not second_pass and lab.task in seen_tasks[opt]:
                continue                                  # first pass: one item per task type
            seen_tasks[opt].add(lab.task)
            want[opt] -= 1
            chosen.append((it, req, lab, opt))

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    done = {json.loads(l)["id"] for l in open(out)} if out.exists() else set()
    spent = 0.0
    with open(out, "a") as f:
        for i, (it, req, lab, opt) in enumerate(chosen, 1):
            if it["id"] in done:
                continue
            if spent >= a.cap_usd:
                print(f"cap reached (${spent:.3f}); stopping"); break
            mi = focal.model_inputs(req, lab)
            fam = "hint" if mi["hint_mode"] else mi["family"]
            client = clients[opt]
            t0 = time.perf_counter()
            try:
                res = focal.egress.send(opt, lab, req, mi["system"], mi["user"],
                                        lambda s, u: client(s, u, max_tokens=ANSWER_TOKENS.get(fam, 400) + THINK_ROOM))
            except EgressBlocked as e:
                row = {"id": it["id"], "option": opt.value, "blocked": str(e)}
                f.write(json.dumps(row) + "\n"); f.flush()
                print(f"{i:2d} {it['id']} {opt.value:3s} BLOCKED {e}"); continue
            if not res.meta.get("cached_response"):
                spent += res.cloud_usd
            row = {"id": it["id"], "task": it["gt"]["task"], "data_class": lab.data_class.name, "option": opt.value,
                   "family": fam, "ok": res.ok, "ttft_ms": res.ttft_ms, "total_ms": res.total_ms,
                   "wall_ms": (time.perf_counter() - t0) * 1000, "in_tokens": res.in_tokens,
                   "out_tokens_incl_thought": res.out_tokens, "thought_tokens": res.meta.get("thought_tokens"),
                   "usd": res.cloud_usd, "served_model": res.served_model,
                   "served_by_other_model": res.meta.get("served_by_other_model"),
                   "cached_response": res.meta.get("cached_response"), "text": res.text}
            f.write(json.dumps(row, ensure_ascii=False) + "\n"); f.flush()
            print(f"{i:2d} {it['id']} {opt.value:3s} {it['gt']['task']:22s} ttft {res.ttft_ms/1000:5.2f}s "
                  f"total {res.total_ms/1000:5.2f}s out {res.out_tokens:5d} (thought {res.meta.get('thought_tokens')}) "
                  f"${res.cloud_usd:.4f} ok={res.ok} model={res.served_model}")
    print(f"live spend this run (estimated): ${spent:.4f}")


if __name__ == "__main__":
    main()
