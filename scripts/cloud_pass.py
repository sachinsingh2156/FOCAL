"""Full Gemini cloud pass: one configuration, gemini-4-carbon at
thinking_level=medium, over every cloud-eligible dev and test request. This spends
money: about $26 for the recorded run.

Same path as the pilot (scripts/cloud_pilot.py): classifier labels -> policy engine -> egress
guard (policy re-check, T3R redaction, hard scrub) -> Gemini. Each request goes once, to the
option the live policy allows (T3 if allowed, else T3R). Requests whose ground truth forbids
the cloud are skipped, so a classifier miss cannot send them. Only synthetic workload items
are sent. Responses are cached (the pilot's 20 cost nothing again).

Spending: a hard cap (--cap_usd, estimated with CloudClient.cost). No new request starts once
spent + the largest in-flight allowance would pass the cap. --dry_run counts and projects the
cost without any API call. Calls run in a small thread pool; a failed call is recorded with
ok=false and is retried on the next run (failures are never cached).

Writes runs/cloud/<split>.jsonl (same row format as the pilot).
Run: python scripts/cloud_pass.py --dry_run
     python scripts/cloud_pass.py --cap_usd 27 --workers 6
"""
from __future__ import annotations

import argparse
import collections
import json
import statistics as st
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal.config import load_costs  # noqa: E402
from focal.egress import EgressBlocked  # noqa: E402
from focal.policy import decide  # noqa: E402
from focal.system import T3_MODEL, build  # noqa: E402
from focal.tiers import CloudClient  # noqa: E402
from focal.types import Option, SystemState  # noqa: E402
from scripts.cloud_pilot import ANSWER_TOKENS, CLOUD_CACHE, THINK_ROOM, gt_allows_cloud  # noqa: E402
from scripts.label_agreement import to_request  # noqa: E402

W = Path("data/workload")
from focal.variant import CLOUD_DIR, cloud_client_class  # noqa: E402
_CC = cloud_client_class()
OUT = CLOUD_DIR
INFLIGHT_ALLOWANCE = 0.12      # $ reserved per running call (pilot max was $0.08)


def plan_requests(focal, splits: list[str]) -> tuple[list[tuple], collections.Counter]:
    chosen, skipped = [], collections.Counter()
    for split in splits:
        for it in map(json.loads, open(W / f"{split}.jsonl")):
            if not gt_allows_cloud(it):
                skipped["ground truth forbids cloud"] += 1
                continue
            req = to_request(it)
            lab = focal.understander(req)
            allowed = decide(lab, req, SystemState(), focal.policy).allowed
            opt = Option.T3 if Option.T3 in allowed else Option.T3R if Option.T3R in allowed else None
            if opt is None:
                skipped["policy allows no cloud option"] += 1
                continue
            chosen.append((split, it, req, lab, opt))
    return chosen, skipped


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--splits", default="dev,test")
    ap.add_argument("--cap_usd", type=float, default=27.0)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--effort", default="medium")
    ap.add_argument("--dry_run", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="only the first N remaining requests (smoke test)")
    a = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    focal = build(json.loads((W / "roster.json").read_text()), json.loads((W / "answer_key.json").read_text()),
                  run_dir=OUT, use_cache=False)
    chosen, skipped = plan_requests(focal, a.splits.split(","))
    done = set()
    for split in a.splits.split(","):
        p = OUT / f"{split}.jsonl"
        if p.exists():
            kept = [r for r in map(json.loads, open(p)) if r.get("ok") or "blocked" in r]
            if not a.dry_run:      # failed rows are retried, so drop them: one row per request
                p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept))
            done |= {(split, r["id"]) for r in kept}
    todo = [c for c in chosen if (c[0], c[1]["id"]) not in done]
    if a.limit:
        todo = todo[:a.limit]
    by = collections.Counter((c[0], c[4].value) for c in chosen)
    print(f"cloud-eligible requests: {len(chosen)} {dict(by)}; skipped {dict(skipped)}; already done {len(done)}; to do {len(todo)}")

    pilot = [r for r in map(json.loads, open("runs/cloud_pilot/dev.jsonl")) if "usd" in r]
    fam_usd = collections.defaultdict(list)
    for r in pilot:
        fam_usd[r["family"]].append(r["usd"])
    mean_all = st.mean(r["usd"] for r in pilot)
    proj = 0.0
    for split, it, req, lab, opt in todo:
        fam = "hint" if focal.model_inputs(req, lab)["hint_mode"] else focal.model_inputs(req, lab)["family"]
        proj += st.mean(fam_usd[fam]) if fam in fam_usd else mean_all
    print(f"projected cost of the remaining requests (pilot means per family): ${proj:.2f}; cap ${a.cap_usd:.2f}")
    if a.dry_run:
        return

    pr = load_costs()["cloud"][T3_MODEL]
    clients = {o: _CC(T3_MODEL, o, effort=a.effort, cache_dir=CLOUD_CACHE, allow_spend=True,
                              price_in=pr["in_per_mtok"], price_out=pr["out_per_mtok"],
                              price_cache_read=pr["cache_read_per_mtok"]) for o in (Option.T3, Option.T3R)}
    lock = threading.Lock()
    state = {"spent": 0.0, "n": 0, "fail": 0}
    files = {s: open(OUT / f"{s}.jsonl", "a") for s in a.splits.split(",")}
    t_start = time.time()

    def run_one(split, it, req, lab, opt) -> None:
        mi = focal.model_inputs(req, lab)
        fam = "hint" if mi["hint_mode"] else mi["family"]
        client = clients[opt]
        t0 = time.perf_counter()
        try:
            res = focal.egress.send(opt, lab, req, mi["system"], mi["user"],
                                    lambda s, u: client(s, u, max_tokens=ANSWER_TOKENS.get(fam, 400) + THINK_ROOM))
        except EgressBlocked as e:
            row = {"id": it["id"], "split": split, "option": opt.value, "blocked": str(e)}
        else:
            row = {"id": it["id"], "split": split, "task": it["gt"]["task"], "data_class": lab.data_class.name,
                   "option": opt.value, "family": fam, "ok": res.ok, "ttft_ms": res.ttft_ms, "total_ms": res.total_ms,
                   "wall_ms": (time.perf_counter() - t0) * 1000, "in_tokens": res.in_tokens,
                   "out_tokens_incl_thought": res.out_tokens, "thought_tokens": res.meta.get("thought_tokens"),
                   "usd": res.cloud_usd, "served_model": res.served_model,
                   "served_by_other_model": res.meta.get("served_by_other_model"),
                   "cached_response": res.meta.get("cached_response"), "error": res.meta.get("error"),
                   "text": res.text}
        with lock:
            if not row.get("cached_response"):
                state["spent"] += row.get("usd") or 0.0
            state["n"] += 1
            state["fail"] += not row.get("ok", True)
            files[split].write(json.dumps(row, ensure_ascii=False) + "\n")
            files[split].flush()
            if state["n"] % 25 == 0 or not row.get("ok", True):
                el = time.time() - t_start
                print(f"[{state['n']}/{len(todo)}] spent ${state['spent']:.2f} failed {state['fail']} "
                      f"{el / 60:.1f} min{'  last error: ' + str(row.get('error'))[:120] if not row.get('ok', True) else ''}",
                      flush=True)

    queue = list(todo)
    running = set()
    stopped = None
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        while queue or running:
            while queue and len(running) < a.workers:
                with lock:
                    if state["spent"] + (len(running) + 1) * INFLIGHT_ALLOWANCE > a.cap_usd:
                        stopped = f"cap: spent ${state['spent']:.2f}, {len(queue)} requests not started"
                        break
                running.add(ex.submit(run_one, *queue.pop(0)))
            if stopped and not running:
                break
            if stopped:
                queue.clear()
            if running:
                finished, running = wait(running, return_when=FIRST_COMPLETED)
                running = set(running)
                for fut in finished:
                    fut.result()
    for f in files.values():
        f.close()
    print(f"done: {state['n']} calls, {state['fail']} failed, live spend (estimated) ${state['spent']:.2f}"
          + (f"; STOPPED by {stopped}" if stopped else ""))


if __name__ == "__main__":
    main()
