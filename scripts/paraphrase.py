"""Paraphrase request wording with mistral:7b (not a tier model;).

Only items marked `paraphrasable` are eligible, and about half of them are chosen (seeded).
A paraphrase is kept only if every protected string survives verbatim: numbers, planted
personal data, question ids, and maths expressions. Results go to
data/workload/paraphrases.json; rerun scripts/make_workload.py afterwards to apply them.
Resumable: existing entries are skipped.
Run: python scripts/paraphrase.py [--limit N]
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal.workload.generate import Gen  # noqa: E402

OUT = Path("data/workload/paraphrases.json")
MODEL = "mistral:7b"
SYSTEM = ("You rewrite requests that students, teachers or school staff type into a school AI assistant. "
          "Rewrite the request so it sounds natural and a little different, as a real person might type it. "
          "Keep the same meaning and the same intent. Do not answer it. Keep every number, name, ID, code and "
          "maths expression exactly as written. Output only the rewritten request, on one line.")


def protected(item: dict) -> list[str]:
    t = item["text"]
    keep = re.findall(r"\d+(?:\.\d+)?", t)
    keep += [p["text"] for p in item["gt"]["pii"]]
    if item.get("question_id"):
        keep.append(item["question_id"])
    keep += re.findall(r"[0-9a-z]+x[^\s?.]*\s*[=+\-][^?]*", t) if "x" in t and "=" in t else []
    return [k for k in keep if k]


def validate(item: dict, new: str) -> tuple[bool, str]:
    if not new or "\n" in new.strip():
        return False, "empty_or_multiline"
    ratio = len(new) / max(1, len(item["text"]))
    if ratio < 0.5 or len(new) > max(2.5 * len(item["text"]), len(item["text"]) + 80):
        return False, f"length_ratio_{ratio:.2f}"
    for k in protected(item):
        if k not in new:
            return False, f"lost:{k}"
    if re.search(r"\b(the answer is|answer:)\b", new, re.I):
        return False, "answered"
    return True, "ok"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--share", type=float, default=0.5)
    args = ap.parse_args()
    items = [i for i in Gen(2026).build() if i["paraphrasable"]]
    rnd = random.Random(99)
    chosen = [i for i in items if rnd.random() < args.share]
    if args.limit:
        chosen = chosen[: args.limit]
    done = json.loads(OUT.read_text()) if OUT.exists() else {}
    todo = [i for i in chosen if i["id"] not in done or done[i["id"]].get("source_text") != i["text"]]
    print(f"eligible={len(items)} chosen={len(chosen)} todo={len(todo)}", flush=True)
    t0 = time.time()
    for n, it in enumerate(todo, 1):
        new, ok, why = "", False, "error"
        for attempt in range(2):
            try:
                r = httpx.post("http://localhost:11434/api/chat", timeout=120, json={
                    "model": MODEL, "stream": False,
                    "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": it["text"]}],
                    "options": {"temperature": 0.8 + 0.1 * attempt, "num_predict": 200, "seed": 7 + attempt}})
                new = r.json()["message"]["content"].strip().strip('"').strip()
                ok, why = validate(it, new)
            except Exception as e:  # keep going; record the failure
                why = f"error:{str(e)[:60]}"
            if ok:
                break
        done[it["id"]] = {"source_text": it["text"], "text": new, "ok": ok, "reason": why, "model": MODEL}
        if n % 20 == 0 or n == len(todo):
            OUT.write_text(json.dumps(done, indent=1, ensure_ascii=False))
            kept = sum(v["ok"] for v in done.values())
            print(f"{n}/{len(todo)} kept={kept} {time.time() - t0:.0f}s", flush=True)
    OUT.write_text(json.dumps(done, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
