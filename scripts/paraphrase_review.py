"""Write data/workload/PARAPHRASE_REVIEW.md: every kept paraphrase next to its original, for
the hand check required by To reject one, add its id to
data/workload/paraphrase_rejects.txt (one id per line) and rerun scripts/make_workload.py."""
from __future__ import annotations

import json
from pathlib import Path

W = Path("data/workload")


def main() -> None:
    d = json.loads((W / "paraphrases.json").read_text())
    kept = sorted((k, v) for k, v in d.items() if v["ok"])
    lines = ["# Paraphrase review", "",
             f"{len(kept)} kept of {len(d)} attempted (mistral:7b). Reject any that change the meaning, "
             "the task or the topic by adding the id to `paraphrase_rejects.txt`.", "",
             "| id | original | paraphrase |", "|---|---|---|"]
    for k, v in kept:
        o = v["source_text"].replace("|", "\\|").replace("\n", " ")
        p = v["text"].replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {k} | {o} | {p} |")
    (W / "PARAPHRASE_REVIEW.md").write_text("\n".join(lines) + "\n")
    print(f"wrote {W / 'PARAPHRASE_REVIEW.md'} ({len(kept)} rows)")


if __name__ == "__main__":
    main()
