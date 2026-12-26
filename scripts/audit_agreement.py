"""Judge–human agreement from a filled hand-audit sheet.

Reads the filled Excel workbook runs/quality/hand_audit_<name>.xlsx if it exists (yes/no in the
yellow "your answer" cells), otherwise the **Human** lines of hand_audit_<name>.md
(e.g. `correct=yes, level=no`). Matches them to the blind key file and reports per rubric
item and overall:
- Cohen's κ between each judge and the human, and between the judges' majority and the human;
- each judge's yes-rate against the human's (which judge is too lenient or too strict);
- mean human Q per model, next to the judges' mean Q, on the audited answers.
Run: python scripts/audit_agreement.py [dev]
"""
from __future__ import annotations

import collections
import json
import re
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal.quality import JUDGED_KIND  # noqa: E402
from scripts.judge import JUDGES  # noqa: E402
from scripts.score import kappa  # noqa: E402


def from_xlsx(path: Path, key: dict) -> dict[str, dict[str, bool]]:
    from openpyxl import load_workbook
    ws = load_workbook(path, read_only=True)["Audit"]
    human: dict[str, dict[str, bool]] = {}
    for row in ws.iter_rows(min_row=4, values_only=True):
        if row[0] is None or str(row[0]) not in key:
            continue
        n = str(row[0])
        pairs = {}
        for c in range(7, 19, 3):                     # (item name, question, your answer) × 4
            item, ans = row[c], row[c + 2]
            if item and isinstance(ans, str) and ans.strip().lower() in ("yes", "no", "y", "n"):
                pairs[item] = ans.strip().lower().startswith("y")
        if set(pairs) == set(key[n]["verdicts"][JUDGES[0]]):
            human[n] = pairs
    return human


def human_labels(audit: str, key: dict) -> dict[str, dict[str, float]]:
    """Human marks for one audit ("dev" or "test" sample), as 1.0 / 0.0 per rubric item.

    FOCAL_HUMAN_LABELS picks the rater: "rater1" (default: runs/quality/hand_audit_<audit>.xlsx),
    "rater2" (the teacher: runs/quality/rater2_<audit>.xlsx), or "consensus" (the mean of both
    raters where both marked the answer, else rater 1's marks; a split vote counts 0.5).
    """
    import os
    mode = os.environ.get("FOCAL_HUMAN_LABELS", "rater1")
    r1 = from_xlsx(Path(f"runs/quality/hand_audit_{audit}.xlsx"), key)
    if mode == "rater1":
        return {n: {k: float(v) for k, v in h.items()} for n, h in r1.items()}
    p2 = Path(f"runs/quality/rater2_{audit}.xlsx")
    if not p2.exists():
        raise SystemExit(f"FOCAL_HUMAN_LABELS={mode} but {p2} is missing")
    r2 = from_xlsx(p2, key)
    if mode == "rater2":
        return {n: {k: float(v) for k, v in h.items()} for n, h in r2.items()}
    if mode == "consensus":
        out = {}
        for n, h in r1.items():
            out[n] = {k: (float(v) + float(r2[n][k])) / 2 if n in r2 else float(v) for k, v in h.items()}
        return out
    raise SystemExit(f"unknown FOCAL_HUMAN_LABELS={mode}")


def main() -> None:
    name = sys.argv[1] if len(sys.argv) > 1 else "dev"
    key = json.loads(Path(f"runs/quality/hand_audit_{name}.key.json").read_text())
    xlsx = Path(f"runs/quality/hand_audit_{name}.xlsx")
    if xlsx.exists():
        human = from_xlsx(xlsx, key)
        print(f"read {xlsx}")
    else:
        human = from_md(Path(f"runs/quality/hand_audit_{name}.md"), key)
        print(f"read runs/quality/hand_audit_{name}.md")
    report(human, key)


def from_md(path: Path, key: dict) -> dict[str, dict[str, bool]]:
    sheet = path.read_text()
    human: dict[str, dict[str, bool]] = {}
    for block in re.split(r"^## ", sheet, flags=re.M)[1:]:
        n = block.split(".", 1)[0].strip()
        m = re.search(r"\*\*Human:\*\*\s*(.*)", block)
        if not m:
            continue
        pairs = dict(re.findall(r"(\w+)\s*=\s*(yes|no|y|n)\b", m.group(1), re.I))
        want = set(key[n]["verdicts"][JUDGES[0]])
        if want and set(pairs) == want:
            human[n] = {k: v.lower().startswith("y") for k, v in pairs.items()}
    return human


def report(human: dict[str, dict[str, bool]], key: dict) -> None:
    print(f"{len(human)} of {len(key)} answers fully audited")
    if not human:
        return
    per = collections.defaultdict(lambda: {"h": [], **{j: [] for j in JUDGES}, "maj": []})
    for n, h in human.items():
        rec = key[n]
        kind = JUDGED_KIND[rec["task"]]
        for item, hv in h.items():
            d = per[f"{kind}.{item}"]
            d["h"].append(hv)
            votes = [rec["verdicts"][j][item] for j in JUDGES]
            for j, v in zip(JUDGES, votes):
                d[j].append(v)
            d["maj"].append(sum(votes) * 2 >= len(votes))      # a tie counts as yes (mean Q ≥ 0.5)
    hdr = " ".join(f"{('κ ' + j)[:16]:>16s}" for j in JUDGES)
    print(f"\n{'item':24s} {'n':>4s} {hdr} {'κ majority':>11s} | yes rate human / " + " / ".join(JUDGES))
    allv = {k: [] for k in ["h", *JUDGES, "maj"]}
    for item, d in sorted(per.items()):
        for k in allv:
            allv[k] += d[k]
        ks = " ".join(f"{kappa(d[j], d['h']):16.2f}" for j in JUDGES)
        rates = " / ".join(f"{sum(d[j]) / len(d[j]):.2f}" for j in JUDGES)
        print(f"{item:24s} {len(d['h']):4d} {ks} {kappa(d['maj'], d['h']):11.2f} | {sum(d['h']) / len(d['h']):.2f} / {rates}")
    ks = " ".join(f"{kappa(allv[j], allv['h']):16.2f}" for j in JUDGES)
    print(f"{'ALL ITEMS':24s} {len(allv['h']):4d} {ks} {kappa(allv['maj'], allv['h']):11.2f}")

    by_model = collections.defaultdict(lambda: ([], []))
    for n, h in human.items():
        rec = key[n]
        hq = sum(h.values()) / len(h)
        jq = st.mean(sum(rec["verdicts"][j].values()) / len(rec["verdicts"][j]) for j in JUDGES)
        by_model[rec["model"]][0].append(hq)
        by_model[rec["model"]][1].append(jq)
    print(f"\n{'model':16s} {'n':>3s} {'human Q':>8s} {'judges Q':>9s}")
    for m, (hq, jq) in sorted(by_model.items()):
        print(f"{m:16s} {len(hq):3d} {st.mean(hq):8.2f} {st.mean(jq):9.2f}")


if __name__ == "__main__":
    main()
