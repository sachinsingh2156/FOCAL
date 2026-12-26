"""Template-disjoint re-split of the workload.

The first split (make_workload.py, stratified by task × bucket) put the same request text in
dev and test: 149 of 831 test items appeared verbatim in dev, 97 of them identical down to the
student and attachments, and test held 135 internal duplicates. Everything fitted on dev
(router rules, planner estimates, thresholds, calibration) was therefore partly tested on
its own data.

This script:
1. drops exact duplicates: same role, text, student, attachments, mode and course as an
   earlier item (kept in all.jsonl with split "dup", left out of dev and test);
2. groups the rest by template skeleton within each task: the text lowercased, with roster
   names masked as NAME and numbers as #, so two requests that differ only in the student
   or the numbers share a group;
3. puts whole groups in dev or test, about one third of each task's items in dev (groups
   shuffled with a fixed seed, added to dev until it reaches its share), so no skeleton
   appears in both splits;
4. moves every per-item result file (local answers, judge verdicts, quality rows, cloud
   answers) to the item's new split. No answer is regenerated: all are stored per item.

The first split is in git (commit 3d4a67e and earlier) and summarised in
data/workload/split_v1.json for reference.

    python scripts/resplit.py --check    → prints the new split, writes nothing
    python scripts/resplit.py            → rewrites data/workload/*.jsonl and the run files
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import random
import re
from pathlib import Path

W = Path("data/workload")
SEED = 2027
DEV_SHARE = 1 / 3
RUN_PAIRS = [   # (dev path, test path): files or directories of per-item JSONL rows with an "id"
    ("runs/measure/dev", "runs/measure/test"),
    ("runs/judge/dev", "runs/judge/test"),
    ("runs/judge/cloud_dev", "runs/judge/cloud_test"),
    ("runs/quality/dev.jsonl", "runs/quality/test.jsonl"),
    ("runs/quality/cloud_dev.jsonl", "runs/quality/cloud_test.jsonl"),
    ("runs/cloud/dev.jsonl", "runs/cloud/test.jsonl"),
]


def norm(t: str) -> str:
    return " ".join(t.lower().split())


def skeleton(text: str, name_re: re.Pattern) -> str:
    t = name_re.sub("NAME", text.lower())
    t = re.sub(r"\d+(?:\.\d+)?", "#", t)
    return " ".join(t.split())


def assign(items: list[dict], roster: list[dict]) -> tuple[dict[str, str], dict]:
    names = sorted({p for s in roster for p in [s["name"], *s["name"].split()]}, key=len, reverse=True)
    name_re = re.compile(r"\b(" + "|".join(map(re.escape, names)) + r")\b", re.I)
    split: dict[str, str] = {}
    seen: dict[tuple, str] = {}
    for it in sorted(items, key=lambda i: i["id"]):
        k = (it["role"], norm(it["text"]), it.get("student_id"), json.dumps(it.get("attachments", {}), sort_keys=True),
             it.get("mode"), it.get("course"))
        if k in seen:
            split[it["id"]] = "dup"
        else:
            seen[k] = it["id"]
    rnd = random.Random(SEED)
    stats = {}
    by_task = collections.defaultdict(list)
    for it in items:
        if split.get(it["id"]) != "dup":
            by_task[it["gt"]["task"]].append(it)
    for task in sorted(by_task):
        groups = collections.defaultdict(list)
        for it in by_task[task]:
            groups[skeleton(it["text"], name_re)].append(it["id"])
        keys = sorted(groups)
        rnd.shuffle(keys)
        target = round(len(by_task[task]) * DEV_SHARE)
        n_dev = 0
        for k in keys:
            # Add a group to dev while that brings dev closer to its share.
            if n_dev < target and abs(n_dev + len(groups[k]) - target) <= abs(n_dev - target):
                for i in groups[k]:
                    split[i] = "dev"
                n_dev += len(groups[k])
            else:
                for i in groups[k]:
                    split[i] = "test"
        stats[task] = {"groups": len(keys), "dev": n_dev, "test": len(by_task[task]) - n_dev}
    return split, stats


def move_rows(split: dict[str, str], write: bool) -> dict[str, int]:
    moved = collections.Counter()
    for dev_p, test_p in RUN_PAIRS:
        dev_p, test_p = Path(dev_p), Path(test_p)
        if dev_p.is_dir():
            rels = sorted({p.relative_to(dev_p) for p in dev_p.rglob("*.jsonl")}
                          | {p.relative_to(test_p) for p in test_p.rglob("*.jsonl")})
            pairs = [(dev_p / r, test_p / r) for r in rels]
        else:
            pairs = [(dev_p, test_p)]
        for d, t in pairs:
            rows = []
            for src, old in ((d, "dev"), (t, "test")):
                if src.exists():
                    rows += [(old, json.loads(l)) for l in open(src) if l.strip()]
            out = {"dev": [], "test": []}
            for old, r in rows:
                new = split.get(r["id"], old)
                if new == "dup":
                    moved["dropped"] += 1
                    continue
                if new != old:
                    moved[f"{old}->{new}"] += 1
                if "split" in r:
                    r["split"] = new
                out[new].append(r)
            if write:
                for p, s in ((d, "dev"), (t, "test")):
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in out[s]))
    return dict(moved)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    items = [json.loads(l) for l in open(W / "all.jsonl")]
    roster = json.loads((W / "roster.json").read_text())
    if any(it["split"] == "dup" for it in items):
        raise SystemExit("all.jsonl is already re-split; restore the first split from git to run again")
    old = {it["id"]: it["split"] for it in items}
    split, stats = assign(items, roster)

    dev_t = {norm(it["text"]) for it in items if split[it["id"]] == "dev"}
    test = [it for it in items if split[it["id"]] == "test"]
    leak = sum(norm(it["text"]) in dev_t for it in test)
    c = collections.Counter(split.values())
    print(f"items {len(items)}: dev {c['dev']}, test {c['test']}, exact duplicates dropped {c['dup']}")
    print(f"test texts also in dev: {leak} (first split: 149)")
    print("per task (skeleton groups, dev/test):", {t: f"{s['groups']}g {s['dev']}/{s['test']}" for t, s in stats.items()})
    moved = move_rows(split, write=False)
    print("run-file rows:", moved)
    if a.check:
        return

    v1 = {"note": "first split (make_workload.py, seed 2026), replaced 8 Dec 2026 by scripts/resplit.py",
          "dev": sorted(i for i, s in old.items() if s == "dev"), "test": sorted(i for i, s in old.items() if s == "test")}
    (W / "split_v1.json").write_text(json.dumps(v1))
    for it in items:
        it["split"] = split[it["id"]]
    files = {"all.jsonl": items, "dev.jsonl": [i for i in items if i["split"] == "dev"],
             "test.jsonl": [i for i in items if i["split"] == "test"]}
    for name, rows in files.items():
        (W / name).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    man = json.loads((W / "manifest.json").read_text())
    man["split_version"] = 2
    man["split_rule"] = ("exact duplicates dropped; groups of the same template skeleton (roster names and numbers "
                         "masked) kept within one split; about 1/3 of each task's items in dev; seed 2027")
    man["dropped_duplicates"] = sorted(i for i, s in split.items() if s == "dup")
    by_task = collections.Counter((i["gt"]["task"], i["split"]) for i in items)
    man["per_task"] = {t: {"dev": by_task[(t, "dev")], "test": by_task[(t, "test")]} for t in sorted({i["gt"]["task"] for i in items})}
    man["n_dev"], man["n_test"] = c["dev"], c["test"]
    man["sha256"] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(W.glob("*"))
                     if p.is_file() and p.name != "manifest.json"}
    (W / "manifest.json").write_text(json.dumps(man, indent=1))
    print("run-file rows written:", move_rows(split, write=True))


if __name__ == "__main__":
    main()
