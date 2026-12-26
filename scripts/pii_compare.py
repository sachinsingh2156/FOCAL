"""FOCAL's privacy layer against Microsoft Presidio and NVIDIA NeMo Guardrails on the
same requests.

Same inputs for every system: the text FOCAL would send to the cloud for each workload request
(the request plus any school-tool context, exactly as scripts/leakage.py builds it). Ground truth is
the generator's planted personal details (PERSON, STUDENT_ID, EMAIL, PHONE), located in that text.
Nothing is tuned: every baseline runs with its documented defaults, chosen before looking at results.

Systems
- focal            FOCAL's scanner as deployed (regex + roster lexicon + cue rules; the router's spans).
- presidio         Presidio AnalyzerEngine, spaCy en_core_web_lg, entities PERSON / EMAIL_ADDRESS /
                   PHONE_NUMBER, default score threshold (0).
- presidio_school  presidio + the school's own knowledge added the way Presidio intends: a deny-list
                   recognizer of roster names and a pattern recognizer for roll numbers / student IDs
                   (the same ID pattern FOCAL uses). The fairest "configured Presidio".
- nemo_sdd         NeMo Guardrails' sensitive-data-detection rail (nemoguardrails 0.25): Presidio built by
                   NeMo's own _create_analyzer at NeMo's default threshold 0.4, same entities.
- nemo_gliner      NeMo's GLiNER PII rail model (nvidia/gliner-pii), run locally with the gliner library at
                   NeMo's default threshold 0.5, labels person / email / phone number / student id.
- focal+presidio, focal+gliner   union of FOCAL's spans with a baseline's (plugging it in as FOCAL's `extra`).
Caveat: FOCAL's rules were extended after reading misses on dev and test (focal/understand.py comments), so
dev and test are in-distribution for FOCAL; the 40-request hold-out, never read, is the fair comparison.

Three steps, two Python environments (Presidio and NeMo pin their own dependencies):
    python scripts/pii_compare.py dump               # FOCAL side: inputs, gold and FOCAL spans
    python scripts/pii_compare.py detect   # baselines' spans
    python scripts/pii_compare.py score              # metrics -> runs/pii_compare/summary.{txt,json}
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "runs/pii_compare"
W = ROOT / "data/workload"
SPLITS = {"dev": "dev.jsonl", "test": "test.jsonl", "holdout": "adversarial_holdout.jsonl"}
GOLD_TYPES = ("PERSON", "STUDENT_ID", "EMAIL", "PHONE")
SYSTEMS = ("focal", "presidio", "presidio_school", "nemo_sdd", "nemo_gliner", "focal+presidio", "focal+gliner")


def _gt(it: dict) -> dict:
    g = it["gt"]
    if isinstance(g, str):
        import ast
        g = ast.literal_eval(g)
    return g


# ------------------------------------------------------------------ step 1: FOCAL side (.venv)


def dump() -> None:
    from focal.egress import spans_in
    from focal.system import build
    from scripts.label_agreement import to_request
    roster = json.loads((W / "roster.json").read_text())
    ak = json.loads((W / "answer_key.json").read_text())
    f = build(roster, ak, run_dir=Path("runs/sim/_tmp"), use_cache=False)
    OUT.mkdir(parents=True, exist_ok=True)
    for split, fn in SPLITS.items():
        rows = []
        for line in open(W / fn):
            it = json.loads(line)
            it["gt"] = _gt(it)
            req = to_request(it)
            lab = f.understander(req)
            user = f.model_inputs(req, lab)["user"]
            gold = sorted({(m.start(), m.end(), p["type"]) for p in it["gt"]["pii"]
                           for m in re.finditer(re.escape(p["text"]), user)})
            rows.append({"id": it["id"], "text": user, "gold": gold, "focal": [list(s) for s in spans_in(user, req.text, lab.pii_spans)],
                         "data_class": it["gt"]["data_class"], "identity_coupled": it["gt"]["identity_coupled"],
                         "focal_class": str(getattr(lab.data_class, "name", lab.data_class)),
                         "student_id": it.get("student_id"), "task": it["gt"]["task"]})
        (OUT / f"inputs_{split}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        print(split, len(rows), "requests,", sum(bool(r["gold"]) for r in rows), "with planted personal details")


# ------------------------------------------------------------------ step 2: baselines (.venv-baselines)


def detect() -> None:
    from presidio_analyzer import AnalyzerEngine, Pattern, PatternRecognizer
    from presidio_analyzer.nlp_engine import NlpEngineProvider
    roster = json.loads((W / "roster.json").read_text())
    ents = ["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER"]
    tmap = {"PERSON": "PERSON", "EMAIL_ADDRESS": "EMAIL", "PHONE_NUMBER": "PHONE", "STUDENT_ID": "STUDENT_ID",
            "ROSTER_NAME": "PERSON"}

    nlp = NlpEngineProvider(nlp_configuration={"nlp_engine_name": "spacy",
                                               "models": [{"lang_code": "en", "model_name": "en_core_web_lg"}]}).create_engine()
    plain = AnalyzerEngine(nlp_engine=nlp)
    school = AnalyzerEngine(nlp_engine=nlp)
    # Roster names as Presidio's deny-list recognizer (full names, exact tokens) and the student-ID pattern
    # FOCAL uses (focal/understand.py _PII_PATTERNS, STUDENT_ID), registered as custom recognizers.
    school.registry.add_recognizer(PatternRecognizer(supported_entity="ROSTER_NAME", deny_list=[r["name"] for r in roster]))
    sid = r"\b(?:roll\s*(?:no\.?|number)\s*:?\s*\d+|[SR]\d{4,}(?:-\d+)?|STU-?\d{3,})\b"
    school.registry.add_recognizer(PatternRecognizer(supported_entity="STUDENT_ID",
                                                     patterns=[Pattern("student_id", "(?i)" + sid, 0.6)]))
    from nemoguardrails.library.sensitive_data_detection.actions import _create_analyzer
    nemo = _create_analyzer(0.4)

    gl = None
    try:
        from gliner import GLiNER
        gl = GLiNER.from_pretrained("nvidia/gliner-pii")
    except Exception as e:  # recorded, not hidden
        print("GLiNER unavailable:", repr(e)[:200])
    glabels = {"person": "PERSON", "email": "EMAIL", "phone number": "PHONE", "student id": "STUDENT_ID"}

    def pres(engine, text, entities):
        return [[r.start, r.end, tmap.get(r.entity_type, r.entity_type)] for r in engine.analyze(text=text, language="en", entities=entities)]

    for split in SPLITS:
        rows = [json.loads(l) for l in open(OUT / f"inputs_{split}.jsonl")]
        res = {s: [] for s in ("presidio", "presidio_school", "nemo_sdd", "nemo_gliner")}
        t0 = time.time()
        for r in rows:
            x = r["text"]
            res["presidio"].append(pres(plain, x, ents))
            res["presidio_school"].append(pres(school, x, ents + ["ROSTER_NAME", "STUDENT_ID"]))
            res["nemo_sdd"].append(pres(nemo, x, ents))
            if gl is not None:
                sp = gl.predict_entities(x, list(glabels), threshold=0.5)
                res["nemo_gliner"].append([[e["start"], e["end"], glabels.get(e["label"], e["label"])] for e in sp])
        for s, v in res.items():
            if v:
                (OUT / f"spans_{s}_{split}.json").write_text(json.dumps(dict(zip([r["id"] for r in rows], v))))
        print(split, len(rows), f"{time.time() - t0:.0f}s", {s: sum(map(len, v)) for s, v in res.items()})


# ------------------------------------------------------------------ step 3: scoring (.venv)


def covered(gold: tuple, spans: list, text: str) -> bool:
    """Strict: every identifying character of the gold span is inside some predicted span (redacting half a
    name leaks the other half). Identifying = letters and digits; for IDs and phones only the digits
    ("roll no 1037" is protected once 1037 is masked)."""
    s, e, typ = gold[0], gold[1], gold[2]
    seg = text[s:e]
    digits_only = typ in ("STUDENT_ID", "PHONE") and any(c.isdigit() for c in seg)
    need = [i for i, c in enumerate(seg) if (c.isdigit() if digits_only else c.isalnum())]
    got = set()
    for a, b, *_ in spans:
        got.update(range(max(a, s) - s, min(b, e) - s))
    return bool(need) and all(i in got for i in need)


def merged(spans: list) -> list[tuple[int, int, str]]:
    """Overlapping spans joined (redact() expects disjoint spans; unions and NER output can overlap)."""
    out: list[list] = []
    for a, b, t in sorted((int(x[0]), int(x[1]), str(x[2])) for x in spans):
        if out and a < out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b, t])
    return [tuple(x) for x in out]


def overlaps(span, golds) -> bool:
    return any(span[0] < g[1] and g[0] < span[1] for g in golds)


def score() -> None:
    import scripts.leakage as lk
    from focal.egress import redact
    roster = json.loads((W / "roster.json").read_text())
    lk._ROSTER = roster
    items = {}
    for split, fn in SPLITS.items():
        for line in open(W / fn):
            it = json.loads(line)
            it["gt"] = _gt(it)
            items[it["id"]] = it
    out, lines = {}, ["Privacy layer vs Presidio and NeMo Guardrails (same inputs, defaults, nothing tuned)", ""]
    for split in SPLITS:
        rows = [json.loads(l) for l in open(OUT / f"inputs_{split}.jsonl")]
        spans = {"focal": {r["id"]: r["focal"] for r in rows}}
        for s in ("presidio", "presidio_school", "nemo_sdd", "nemo_gliner"):
            p = OUT / f"spans_{s}_{split}.json"
            if p.exists():
                spans[s] = json.loads(p.read_text())
        for other in ("presidio", "nemo_gliner"):   # plugged in as FOCAL's `extra` scanner (union of spans)
            if other in spans:
                spans[f"focal+{other.split('_')[-1]}"] = {k: spans["focal"][k] + spans[other][k] for k in spans["focal"]}
        res = {}
        n_gold = collections.Counter(g[2] for r in rows for g in r["gold"])
        with_gold = [r for r in rows if r["gold"]]
        without = [r for r in rows if not r["gold"]]
        for s, sp in spans.items():
            hit = collections.Counter()
            for r in rows:
                for g in r["gold"]:
                    hit[g[2]] += covered(g, sp[r["id"]], r["text"])
            tot = sum(n_gold.values())
            # precision over predicted spans in requests that have gold spans; false alarms in requests with none
            pred = [(r, x) for r in with_gold for x in sp[r["id"]]]
            tp = sum(overlaps(x, r["gold"]) for r, x in pred)
            fa = sum(bool(sp[r["id"]]) for r in without)
            full = sum(all(covered(g, sp[r["id"]], r["text"]) for g in r["gold"]) for r in with_gold)
            res[s] = {"recall": round(sum(hit.values()) / tot, 3) if tot else None,
                      "recall_by_type": {t: f"{hit[t]}/{n_gold[t]}" for t in GOLD_TYPES if n_gold[t]},
                      "precision": round(tp / len(pred), 3) if pred else None,
                      "requests_fully_protected": f"{full}/{len(with_gold)}",
                      "false_alarm_requests": f"{fa}/{len(without)}",
                      "false_alarm_rate": round(fa / len(without), 3) if without else None}
            if split == "test":   # re-identification after redaction with this system's spans (RQ4 attacker ladder)
                sent = []
                for r in rows:
                    it = items[r["id"]]
                    for tid in lk.targets(it, roster):
                        sent.append((tid, redact(r["text"], merged(sp[r["id"]])).text))
                a = lk.attack(sent, roster)
                res[s]["reid_after_redaction"] = {k: a[k]["rate"] for k in ("A0", "A1", "A2", "A3")}
                res[s]["reid_n"] = a["n"]
        out[split] = res
        lines.append(f"{split}: {len(rows)} requests, {len(with_gold)} with planted personal details "
                     f"({dict(n_gold)}), {len(without)} without")
        lines.append(f"  {'system':16s} {'recall':>6s} {'precision':>9s} {'fully prot.':>11s} {'false alarm':>11s}  by type")
        for s, v in res.items():
            lines.append(f"  {s:16s} {v['recall']!s:>6s} {v['precision']!s:>9s} {v['requests_fully_protected']:>11s} "
                         f"{v['false_alarm_requests']:>11s}  {v['recall_by_type']}"
                         + (f"  re-id after redaction A0-A3 {v['reid_after_redaction']}" if "reid_after_redaction" in v else ""))
        lines.append("")
    # What redaction alone cannot do: requests whose ground truth forbids the cloud whatever is masked.
    lines.append("Requests a redact-then-send design (Presidio or NeMo alone) would still send to the cloud,")
    lines.append("although the ground truth keeps them on the school's machines:")
    pol = {}
    for split in SPLITS:
        rows = [json.loads(l) for l in open(OUT / f"inputs_{split}.jsonl")]
        sens = sum(r["data_class"] == "SENSITIVE" for r in rows)
        coup = sum(bool(r["identity_coupled"]) and r["data_class"] != "SENSITIVE" for r in rows)
        pol[split] = {"requests": len(rows), "sensitive": sens, "identity_coupled_not_sensitive": coup}
        lines.append(f"  {split}: {sens} SENSITIVE (health, safeguarding, discipline...) + {coup} identity-coupled "
                     f"of {len(rows)}; FOCAL's policy keeps these local")
    out["redact_then_send_exposure"] = pol
    (OUT / "summary.json").write_text(json.dumps(out, indent=1))
    (OUT / "summary.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["dump", "detect", "score"])
    {"dump": dump, "detect": detect, "score": score}[ap.parse_args().step]()
