"""Build the workload: generate, apply validated paraphrases (if any), split, hash.

Outputs in data/workload/: all.jsonl, dev.jsonl, test.jsonl, roster.json, answer_key.json,
manifest.json (sha256 of every file + counts). Splits are stratified by task x bucket,
1/3 dev and 2/3 test, and fixed by the seed. Run: python scripts/make_workload.py
"""
from __future__ import annotations

import collections
import hashlib
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal.workload.generate import Gen  # noqa: E402

OUT = Path("data/workload")
SEED = 2026


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    g = Gen(SEED)
    items = g.build()

    para_path = OUT / "paraphrases.json"
    n_para = 0
    rej_path = OUT / "paraphrase_rejects.txt"
    rejects = {l.strip() for l in rej_path.read_text().splitlines() if l.strip()} if rej_path.exists() else set()
    if para_path.exists():
        para = json.loads(para_path.read_text())
        for it in items:
            p = para.get(it["id"])
            if p and p.get("ok") and p.get("source_text") == it["text"] and it["id"] not in rejects:
                it["original_text"] = it["text"]
                it["text"] = p["text"]
                it["paraphrased"] = True
                n_para += 1

    strata = collections.defaultdict(list)
    for it in items:
        strata[(it["gt"]["task"], it["gt"]["bucket"])].append(it)
    rnd = random.Random(SEED)
    for key in sorted(strata):
        group = strata[key]
        rnd.shuffle(group)
        n_dev = round(len(group) / 3)
        for j, it in enumerate(group):
            it["split"] = "dev" if j < n_dev else "test"

    files = {
        "all.jsonl": items,
        "dev.jsonl": [i for i in items if i["split"] == "dev"],
        "test.jsonl": [i for i in items if i["split"] == "test"],
    }
    for name, rows in files.items():
        with open(OUT / name, "w") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    (OUT / "roster.json").write_text(json.dumps(g.roster, indent=1))
    (OUT / "answer_key.json").write_text(json.dumps(g.answer_key, indent=1))

    def sha(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    by_task = collections.Counter((i["gt"]["task"], i["split"]) for i in items)
    by_bucket = collections.Counter((i["gt"]["bucket"], i["split"]) for i in items)
    slices = collections.Counter(s for i in items for s in i["slices"])
    manifest = {
        "seed": SEED, "n": len(items), "paraphrased": n_para,
        "sha256": {p.name: sha(p) for p in sorted(OUT.glob("*")) if p.name != "manifest.json"},
        "per_task": {t: {"dev": by_task[(t, "dev")], "test": by_task[(t, "test")]}
                     for t in sorted({i["gt"]["task"] for i in items})},
        "per_bucket": {b: {"dev": by_bucket[(b, "dev")], "test": by_bucket[(b, "test")]} for b in ("low", "med", "high")},
        "slices": dict(slices),
        "data_class": dict(collections.Counter(i["gt"]["data_class"] for i in items)),
        "roles": dict(collections.Counter(i["role"] for i in items)),
    }
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=1))
    print(json.dumps({k: manifest[k] for k in ("n", "paraphrased", "per_bucket", "slices", "data_class", "roles")}, indent=1))
    print("per task (dev/test):", {t: f"{v['dev']}/{v['test']}" for t, v in manifest["per_task"].items()})


if __name__ == "__main__":
    main()
