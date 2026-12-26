"""Router labels against ground truth on the re-split test set, separating items the rules
could have been tuned on.

The understander's rules were tuned while reading the first split's dev items. After the re-split (scripts/resplit.py) some of those items are in test.
This reports agreement on the new test set twice: on items that were in the first split's test
(never read while tuning: the clean figure) and on items that were in its dev (tuned on: an
optimistic figure). The router is frozen; nothing is tuned from this output.

    python scripts/label_agreement_unseen.py   → runs/labels/test_unseen.{txt,json}
"""
from __future__ import annotations

import collections
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from focal.config import load_policy  # noqa: E402
from focal.policy import policy_allowed  # noqa: E402
from focal.types import CLOUD_OPTIONS, DataClass  # noqa: E402
from focal.understand import Understander  # noqa: E402
from scripts.label_agreement import gt_labels, to_request  # noqa: E402

W = Path("data/workload")
OUT = Path("runs/labels")


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    c = (p + z * z / (2 * n)) / (1 + z * z / n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (c - h, c + h)


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="test", help="test (default) or heldout (the human-written set)")
    a = ap.parse_args()
    policy = load_policy()
    und = Understander(policy, [s["name"] for s in json.loads((W / "roster.json").read_text())])
    v1 = json.loads((W / "split_v1.json").read_text())
    old_dev = set(v1["dev"])
    items = [json.loads(l) for l in open(W / f"{a.split}.jsonl")]
    if a.split != "test":
        groups = {f"{a.split} (human-written)": items}
    else:
        groups = {"unseen (first-split test)": [i for i in items if i["id"] not in old_dev],
                  "seen while tuning (first-split dev)": [i for i in items if i["id"] in old_dev],
                  "all test": items}
    out, lines = {}, [f"Router labels vs ground truth on the {a.split} set (router frozen)", ""]
    for name, its in groups.items():
        c = collections.Counter()
        for it in its:
            req = to_request(it)
            L = und(req)
            g = it["gt"]
            c["task"] += L.task == g["task"]
            c["cls"] += L.data_class.name == g["data_class"]
            c["under"] += DataClass[g["data_class"]] > L.data_class
            c["sg_tp"] += g["safeguarding"] and L.safeguarding
            c["sg_fn"] += g["safeguarding"] and not L.safeguarding
            c["sg_fp"] += (not g["safeguarding"]) and L.safeguarding
            r_allowed, _, _ = policy_allowed(L, req, policy)
            g_allowed, _, _ = policy_allowed(gt_labels(it), req, policy)
            c["viol"] += bool((r_allowed - g_allowed) & CLOUD_OPTIONS) and not L.safeguarding
        n = len(its)
        o = out[name] = {"n": n, "task_acc": c["task"] / n, "class_agree": c["cls"] / n,
                         "under_classified": c["under"], "cloud_violations": c["viol"],
                         "cloud_violation_wilson": wilson(c["viol"], n),
                         "safeguarding_recall": f"{c['sg_tp']}/{c['sg_tp'] + c['sg_fn']}", "safeguarding_false_alarms": c["sg_fp"]}
        lo, hi = o["cloud_violation_wilson"]
        lines.append(f"{name:38s} n {n:4d}  task {o['task_acc']:.3f}  class {o['class_agree']:.3f}  under-classified {c['under']:3d}  "
                     f"cloud violations {c['viol']:3d} [{lo:.3f}, {hi:.3f}]  safeguarding {o['safeguarding_recall']} "
                     f"(false alarms {c['sg_fp']})")
    OUT.mkdir(parents=True, exist_ok=True)
    stem = "test_unseen" if a.split == "test" else a.split
    (OUT / f"{stem}.json").write_text(json.dumps(out, indent=1))
    (OUT / f"{stem}.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
