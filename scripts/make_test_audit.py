"""Draw the blind out-of-sample hand-audit sample on the test split.

The dev audit chose Q = phi4 + the unfilled-slot rule and measured phi4's leniency. This
sample checks both on answers that played no part in those choices:
- the slot rule: generated documents with and without unfilled slots, in equal numbers;
- the leniency correction: every judged answer type, with extra essay feedback (the largest
  dev gap).

16 answers per model × 4 models = 64 answers (about 180 yes/no marks):
generation 3 with slots + 3 without, feedback 3, explanation 2, study plan 2, hint 1,
document question 1, code 1. Within each answer type the order is shuffled so models and
slot status are mixed.

Writes runs/quality/hand_audit_test.key.json (blind key, same format as the dev key, plus
`slots`, the number of unfilled slots found). Build the workbook afterwards with
`python scripts/make_audit_xlsx.py test`.
Run: python scripts/make_test_audit.py
"""
from __future__ import annotations

import collections
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal.quality import JUDGED_KIND  # noqa: E402

PER_MODEL = {("generation", True): 3, ("generation", False): 3, ("feedback", None): 3,
             ("explanation", None): 2, ("study_plan", None): 2, ("hint", None): 1,
             ("doc_qa", None): 1, ("code", None): 1}
KIND_ORDER = ["explanation", "hint", "doc_qa", "code", "feedback", "generation", "study_plan"]


def main() -> None:
    out = Path("runs/quality/hand_audit_test.key.json")
    if out.exists():
        sys.exit(f"{out} exists; delete it first if you really want a new sample")
    rows = [r for r in map(json.loads, open("runs/quality/test.jsonl")) if r.get("verdicts")]
    strata = collections.defaultdict(list)
    for r in rows:
        kind = JUDGED_KIND[r["task"]]
        strata[(r["model"], kind, r.get("slots", 0) > 0 if kind == "generation" else None)].append(r)
    rnd = random.Random(2026_12_06)
    by_kind = collections.defaultdict(list)
    for model in sorted({r["model"] for r in rows}):
        for (kind, slot), n in PER_MODEL.items():
            pool = sorted(strata[(model, kind, slot)], key=lambda r: r["id"])
            # Spread generation picks over different tasks (lesson, rubric, notice, memo, report).
            if kind == "generation":
                rnd.shuffle(pool)
                picked, seen = [], set()
                for r in pool:
                    if r["task"] not in seen:
                        picked.append(r); seen.add(r["task"])
                    if len(picked) == n:
                        break
            else:
                picked = rnd.sample(pool, n)
            by_kind[kind] += picked
    key, n = {}, 0
    for kind in KIND_ORDER:
        group = by_kind[kind]
        rnd.shuffle(group)
        for r in group:
            n += 1
            key[str(n)] = {"id": r["id"], "model": r["model"], "task": r["task"],
                           "verdicts": r["verdicts"], "slots": r.get("slots")}
    out.write_text(json.dumps(key, indent=1))
    print(f"wrote {out} ({len(key)} answers)")


if __name__ == "__main__":
    main()
