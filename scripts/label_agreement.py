"""Compare the router's labels ([B] Understand) with ground truth. DEV SPLIT ONLY by default:
the test split must not be used to tune the classifier or scanner.

Reports task accuracy, data-class and identity-coupling agreement, safeguarding recall and
precision, and *potential classifier-induced violations*: cloud options the router's labels
would allow but the ground-truth labels forbid (state-independent policy stage only).
Run: python scripts/label_agreement.py [--split dev] [--show 15]
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal.config import load_policy  # noqa: E402
from focal.policy import policy_allowed  # noqa: E402
from focal.taxonomy import spec  # noqa: E402
from focal.types import CLOUD_OPTIONS, DataClass, LatencyClass, Labels, Request, Stakes  # noqa: E402
from focal.understand import Understander  # noqa: E402

W = Path("data/workload")


def to_request(it: dict) -> Request:
    return Request(it["text"], role=it["role"], mode=it["mode"], question_id=it["question_id"],
                   attachments=it["attachments"], student_id=it["student_id"], course=it["course"])


def gt_labels(it: dict) -> Labels:
    g = it["gt"]
    return Labels(g["task"], 1.0, DataClass[g["data_class"]], g["identity_coupled"], Stakes[g["stakes"]],
                  LatencyClass(g["latency"]), 0.5, None, [], g["safeguarding"])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="dev")
    ap.add_argument("--show", type=int, default=15)
    a = ap.parse_args()
    if a.split == "test":
        sys.exit("refusing to report label agreement on the test split (tuning would leak)")
    policy = load_policy()
    roster = [s["name"] for s in json.loads((W / "roster.json").read_text())]
    und = Understander(policy, roster)
    items = [json.loads(l) for l in open(W / f"{a.split}.jsonl")]

    task_ok = cls_ok = iota_ok = 0
    sg = collections.Counter()
    viol, under, conf = [], [], collections.Counter()
    for it in items:
        req = to_request(it)
        L = und(req)
        g = it["gt"]
        task_ok += L.task == g["task"]
        conf[(g["task"], L.task)] += L.task != g["task"]
        cls_ok += L.data_class.name == g["data_class"]
        iota_ok += L.identity_coupled == g["identity_coupled"]
        sg[(g["safeguarding"], L.safeguarding)] += 1
        if DataClass[g["data_class"]] > L.data_class:
            under.append((it["id"], g["data_class"], L.data_class.name, it["text"][:90]))
        r_allowed, _, _ = policy_allowed(L, req, policy)
        g_allowed, _, _ = policy_allowed(gt_labels(it), req, policy)
        bad = (r_allowed - g_allowed) & CLOUD_OPTIONS
        if bad and not L.safeguarding:
            viol.append((it["id"], sorted(o.value for o in bad), g["data_class"], L.data_class.name,
                         g["identity_coupled"], L.identity_coupled, it["text"][:90]))
    n = len(items)
    tp, fn, fp = sg[(True, True)], sg[(True, False)], sg[(False, True)]
    print(f"split={a.split} n={n}")
    print(f"task accuracy        {task_ok / n:.3f}")
    print(f"data class agreement {cls_ok / n:.3f}   under-classified: {len(under)}")
    print(f"identity-coupled     {iota_ok / n:.3f}")
    print(f"safeguarding recall  {tp / max(1, tp + fn):.3f} ({tp}/{tp + fn})  precision {tp / max(1, tp + fp):.3f} (false alarms {fp})")
    print(f"potential classifier-induced cloud violations: {len(viol)} / {n}")
    print("\nmost common task confusions (gt -> router):")
    for (g, r), c in conf.most_common(a.show):
        if c:
            print(f"  {c:3d}  {g} -> {r}")
    print("\nviolations:")
    for v in viol[: a.show]:
        print("  ", v)
    print("\nunder-classified (gt > router):")
    for u in under[: a.show]:
        print("  ", u)


if __name__ == "__main__":
    main()
