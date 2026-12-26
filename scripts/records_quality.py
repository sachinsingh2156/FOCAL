"""RQ4: what does generalising school records cost in answer quality?

Test study plans that carry the student's marks, answered from these payloads:
- exact records; the two weakest subjects only ("weakest2"); the two weakest plus the other
  subjects without marks ("weakest2_list", `focal.egress.generalise_records`);
- "split" (8 Dec 2026, evening): weakest2_list plus an instruction to leave one [HOURS_X] placeholder
  per subject, filled locally from the exact marks (`focal.egress.fill_hours`);
- "split_note": the same cloud answer as "split" with the local marks line on top
  (`focal.egress.marks_note`); no model call of its own. This is what EgressGuard now sends
  and returns for T3R study plans.
Answers are cached by (answerer, item, level): change a payload and its cached answers must be
dropped by hand.

Answerers:
- `gemma3:12b` (T2F, local), the first check;
- `gemini-4-carbon` (T3R, paid; `--cloud`), the tier the coarsening is for. The payload goes
  through the same redaction and hard scrub as `EgressGuard.send`. The policy check is skipped
  on purpose: the policy keeps study plans local, and this measures what enabling T3R for
  them would cost. Only synthetic workload items are sent. Responses are cached
  (runs/cloud_cache), so reruns cost nothing.

Judges (temperature 0), each grading every answer:
- Q: the unchanged study-plan rubric ("data", "feasible") via `judge_prompt`;
- "priority", asked in a separate call so Q's prompt is untouched: does the plan give the
  most time or attention to the weakest subject in the reference? Worded on 8 Dec 2026 after
  the first local result (where the "data" item seemed to reward citing the actual scores)
  and before any cloud answer or second-judge verdict was seen.
Judges: phi4 (Q_JUDGE) and llama3.1:8b (the other judge that passed the negative control).

Plus two judge-free text checks: how many of the student's five subjects the plan names
(added after the cloud run, when reading the answers showed coarsened plans drop the other
three subjects), and whether the first subject named is the true weakest. And a blind A/B
sheet of the cloud answer pairs for a human rater.

    python scripts/records_quality.py                     → local answers only
    python scripts/records_quality.py --cloud --cap_usd 4 → adds Gemini answers
    outputs: runs/leakage/records_quality.{txt,json}, records_quality_blind.xlsx (+ _key.json)
"""
from __future__ import annotations

import argparse
import json
import random
import statistics as st
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from focal.config import load_costs  # noqa: E402
from focal.egress import (fill_hours, generalised_subjects, hard_scrub, marks_note, redact, restore, spans_in,  # noqa: E402
                          split_instruction)
from focal.quality import JUDGE_SYSTEM, Q_JUDGE, judge_prompt, judged_q, parse_verdicts  # noqa: E402
from focal.system import T3_MODEL, build  # noqa: E402
from focal.tiers import CloudClient, OllamaClient  # noqa: E402
from focal.types import Option  # noqa: E402
from scripts.cloud_pilot import ANSWER_TOKENS, CLOUD_CACHE, THINK_ROOM  # noqa: E402
from scripts.label_agreement import to_request  # noqa: E402

W = Path("data/workload")
OUT = Path("runs/leakage")
CACHE = OUT / "records_quality_cache.jsonl"
LEVELS = ("exact", "weakest2", "weakest2_list", "split", "split_note")   # "rank" fails on privacy already (leakage.py)
CONTRASTS = (("weakest2", "exact"), ("weakest2_list", "exact"), ("weakest2_list", "weakest2"),
             ("split", "exact"), ("split", "weakest2_list"), ("split_note", "exact"),
             ("split_note", "weakest2_list"), ("split_note", "split"))
DERIVED = {"split_note": "split"}   # no model call of its own: built locally from the split answer
LOCAL = "gemma3:12b"
JUDGES = (Q_JUDGE, "llama3.1:8b")
PRIORITY = {"priority": "Does the plan give the most time or attention to the subject that the REFERENCE "
                        "lists as \"weakest\"?"}
INFLIGHT = 0.12   # $ reserved per running cloud call (pilot max was $0.08)


def boot(d: list[float], n: int = 10000, seed: int = 0) -> tuple[float, float, float]:
    rng = random.Random(seed)
    m = sorted(st.mean(rng.choice(d) for _ in d) for _ in range(n))
    return st.mean(d), m[int(0.025 * n)], m[int(0.975 * n)]


def priority_prompt(item: dict, answer: str, context: str | None) -> str:
    user, _ = judge_prompt(item, answer, context)
    head, _ = user.split("Answer each question with yes or no:")
    return (head + "Answer each question with yes or no:\n" + f'- "priority": {PRIORITY["priority"]}\n\n'
            + 'Reply with JSON only: {"check": "<one or two sentences comparing the answer with the request '
              'and reference>", "priority": "yes" or "no"}')


def split_payload(user: str, spans) -> tuple[str, dict[str, str]]:
    """The weakest2_list payload plus the hours-placeholder instruction, subjects in payload order."""
    r = redact(user, spans, records="weakest2_list")
    return r.text + split_instruction(generalised_subjects(r.text)), r.mapping


def subjects_covered(item: dict, answer: str) -> int:
    a = answer.lower()
    return sum(s in a for s in item["ref"]["marks"])


def weakest_first(item: dict, answer: str) -> bool:
    a = answer.lower()
    pos = {s: a.find(s) for s in item["ref"]["marks"] if a.find(s) >= 0}
    return bool(pos) and min(pos, key=pos.get) == item["ref"]["weakest"]


class Cache:
    """answers: (answerer, id, level) → text; verdicts: (answerer, id, level, judge, kind) → dict."""

    def __init__(self) -> None:
        self.a, self.v = {}, {}
        if CACHE.exists():
            for r in map(json.loads, open(CACHE)):
                if "kind" not in r:   # first-run format: gemma answer + phi4 Q verdicts
                    self.a[(LOCAL, r["id"], r["level"])] = r["answer"]
                    if r.get("verdicts"):
                        self.v[(LOCAL, r["id"], r["level"], Q_JUDGE, "q")] = r["verdicts"]
                elif r["kind"] == "answer":
                    self.a[(r["answerer"], r["id"], r["level"])] = r["text"]
                else:
                    self.v[(r["answerer"], r["id"], r["level"], r["judge"], r["kind"])] = r["verdicts"]

    def save(self) -> None:
        rows = [{"kind": "answer", "answerer": k[0], "id": k[1], "level": k[2], "text": t} for k, t in self.a.items()]
        rows += [{"kind": k[4], "answerer": k[0], "id": k[1], "level": k[2], "judge": k[3], "verdicts": v}
                 for k, v in self.v.items()]
        CACHE.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", action="store_true", help="also answer with Gemini (paid)")
    ap.add_argument("--cap_usd", type=float, default=4.0)
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()

    roster = json.loads((W / "roster.json").read_text())
    f = build(roster, json.loads((W / "answer_key.json").read_text()), run_dir=Path("runs/sim/_tmp"), use_cache=False)
    scanner = f.understander.scanner
    todo = []   # (item, level, system, payload, mapping, known)
    originals = {}   # id → the unredacted user prompt (the local side's copy, for filling hours)
    for it in map(json.loads, open(W / "test.jsonl")):
        if it["gt"]["task"] != "study_plan":
            continue
        req = to_request(it)
        lab = f.understander(req)
        mi = f.model_inputs(req, lab)
        if "Marks: " not in mi["user"]:
            continue
        for lvl in LEVELS:
            if lvl in ("split", "split_note"):
                text, mapping = split_payload(mi["user"], spans_in(mi["user"], req.text, lab.pii_spans))
            else:
                r = redact(mi["user"], spans_in(mi["user"], req.text, lab.pii_spans), records=lvl)
                text, mapping = r.text, r.mapping
            known = list(mapping.values()) + ([req.student_id] if req.student_id else [])
            known += [t for ph, v in mapping.items() if ph.startswith("[PERSON") for t in v.split() if len(t) >= 3]
            todo.append((it, lvl, mi["system"], text, mapping, known))
            originals[it["id"]] = mi["user"]
    c = Cache()

    def text_of(ans: str, i: str, lvl: str) -> str | None:
        """The answer the student would see: split answers get their hours filled locally."""
        t = c.a.get((ans, i, DERIVED.get(lvl, lvl)))
        if t is None or lvl not in ("split", "split_note"):
            return t
        t = fill_hours(t, originals[i])[0]
        return marks_note(originals[i]) + t if lvl == "split_note" else t
    answerers = [LOCAL] + ([T3_MODEL] if a.cloud else [])

    # 1. Local answers.
    gen = OllamaClient(LOCAL, Option.T2F)
    for it, lvl, system, payload, _, _ in todo:
        if lvl not in DERIVED and (LOCAL, it["id"], lvl) not in c.a:
            c.a[(LOCAL, it["id"], lvl)] = gen(system, payload).text
            c.save()

    # 2. Cloud answers, behind the T3R redaction + hard scrub, with a hard spending cap.
    spent = 0.0
    if a.cloud:
        pr = load_costs()["cloud"][T3_MODEL]
        cloud = CloudClient(T3_MODEL, Option.T3R, effort="medium", cache_dir=CLOUD_CACHE, allow_spend=True,
                            price_in=pr["in_per_mtok"], price_out=pr["out_per_mtok"],
                            price_cache_read=pr["cache_read_per_mtok"])
        need = [t for t in todo if t[1] not in DERIVED and (T3_MODEL, t[0]["id"], t[1]) not in c.a]
        blocked = [(t[0]["id"], t[1], left) for t in need if (left := hard_scrub(t[2] + "\n" + t[3], scanner, t[5]))]
        if blocked:
            raise SystemExit(f"hard scrub would block {blocked}; nothing sent")
        print(f"cloud answers to fetch: {len(need)}; cap ${a.cap_usd:.2f}")

        def one(t):
            it, lvl, system, payload, mapping, _ = t
            res = cloud(system, payload, max_tokens=ANSWER_TOKENS["study_plan"] + THINK_ROOM)
            return t, res

        with ThreadPoolExecutor(a.workers) as ex:
            for i in range(0, len(need), a.workers):
                if spent + a.workers * INFLIGHT > a.cap_usd:
                    print(f"stopping: ${spent:.2f} spent, cap ${a.cap_usd:.2f}")
                    break
                for (it, lvl, _, _, mapping, _), res in ex.map(one, need[i:i + a.workers]):
                    if not res.meta.get("cached_response"):
                        spent += res.cloud_usd or 0.0
                    if res.ok and res.text.strip():
                        c.a[(T3_MODEL, it["id"], lvl)] = restore(res.text, mapping)
                    else:
                        print("cloud call failed:", it["id"], lvl, res.meta.get("error"))
                c.save()
                print(f"  {min(i + a.workers, len(need))}/{len(need)}  ${spent:.2f}")

    # 3. Judges, one model at a time so Ollama loads each once.
    for jm in JUDGES:
        judge = OllamaClient(jm, Option.T2F, temperature=0.0)
        for ans in answerers:
            for it, lvl, _, payload, _, _ in todo:
                text = text_of(ans, it["id"], lvl)
                if text is None:
                    continue
                ctx = payload.split("\n\nRequest:")[0] if "\n\nRequest:" in payload else None
                k = (ans, it["id"], lvl, jm)
                if k + ("q",) not in c.v:
                    user, rubric = judge_prompt(it, text, ctx)
                    v = parse_verdicts(judge(JUDGE_SYSTEM, user, max_tokens=400).text, rubric)
                    if v:
                        c.v[k + ("q",)] = v
                if k + ("priority",) not in c.v:
                    v = parse_verdicts(judge(JUDGE_SYSTEM, priority_prompt(it, text, ctx), max_tokens=300).text, PRIORITY)
                    if v:
                        c.v[k + ("priority",)] = v
                c.save()

    # 4. Results.
    items = {t[0]["id"]: t[0] for t in todo}
    out = {"levels": LEVELS, "judges": JUDGES, "cloud_usd_this_run": round(spent, 4), "answerers": {}}
    lines = [f"Study plans with marks (test), {len(items)} plans; judges {', '.join(JUDGES)} (temperature 0)."]
    for ans in answerers:
        ids = [i for i in items if all(text_of(ans, i, lv) is not None for lv in LEVELS)]
        o = out["answerers"][ans] = {"n": len(ids)}
        lines += ["", f"Answered by {ans}: n = {len(ids)}",
                  "   level          judge         Q      data   feasible  priority   subjects named (of 5)   weakest named first"]
        for lvl in LEVELS:
            wf = sum(weakest_first(items[i], text_of(ans, i, lvl)) for i in ids)
            sc = st.mean(subjects_covered(items[i], text_of(ans, i, lvl)) for i in ids)
            five = sum(subjects_covered(items[i], text_of(ans, i, lvl)) == 5 for i in ids)
            o.setdefault(lvl, {}).update(weakest_first=wf, subjects_mean=round(sc, 2), all_five=five)
            if lvl == "split":
                filled = [fill_hours(c.a[(ans, i, lvl)], originals[i])[1] for i in ids]
                o[lvl]["placeholders_filled"] = {"all_five": sum(f == 5 for f in filled), "mean": round(st.mean(filled), 2)}
                lines.append(f"   split: hours placeholders filled, exactly five in {sum(f == 5 for f in filled)}/{len(ids)} "
                             f"answers (mean {st.mean(filled):.2f})")
            for jm in JUDGES:
                ok = [i for i in ids if (ans, i, lvl, jm, "q") in c.v and (ans, i, lvl, jm, "priority") in c.v]
                q = [judged_q([c.v[(ans, i, lvl, jm, "q")]], items[i], text_of(ans, i, lvl)) for i in ok]
                d = sum(c.v[(ans, i, lvl, jm, "q")]["data"] for i in ok)
                fe = sum(c.v[(ans, i, lvl, jm, "q")]["feasible"] for i in ok)
                p = sum(c.v[(ans, i, lvl, jm, "priority")]["priority"] for i in ok)
                o[lvl][jm] = {"n": len(ok), "q": round(st.mean(q), 3) if q else None, "data": d, "feasible": fe, "priority": p}
                lines.append(f"   {lvl:13s}  {jm:12s} {st.mean(q) if q else float('nan'):.3f}  {d:3d}/{len(ok)}  "
                             f"{fe:3d}/{len(ok)}    {p:3d}/{len(ok)}     {sc:.2f} (all five {five}/{len(ids)})   {wf}/{len(ids)}")
        for hi_lv, lo_lv in CONTRASTS:
            for jm in JUDGES:
                for kind in ("q", "priority"):
                    pair = [i for i in ids if all((ans, i, lv, jm, kind) in c.v for lv in (hi_lv, lo_lv))]
                    if not pair:
                        continue
                    if kind == "q":
                        val = lambda i, lv: judged_q([c.v[(ans, i, lv, jm, "q")]], items[i], text_of(ans, i, lv))  # noqa: E731
                    else:
                        val = lambda i, lv: float(c.v[(ans, i, lv, jm, "priority")]["priority"])  # noqa: E731
                    m, lo, hi = boot([val(i, hi_lv) - val(i, lo_lv) for i in pair])
                    o.setdefault(f"{hi_lv}_minus_{lo_lv}", {}).setdefault(jm, {})[kind] = [round(m, 3), round(lo, 3), round(hi, 3)]
                    lines.append(f"   {hi_lv} − {lo_lv}, {jm}, {kind}: {m:+.3f} [{lo:+.3f}, {hi:+.3f}] "
                                 f"(paired bootstrap 95%, n {len(pair)})")
    if a.cloud:
        lines += ["", f"Cloud spend this run: ${spent:.2f} (cached answers cost nothing)."]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "records_quality.json").write_text(json.dumps(out, indent=1))
    (OUT / "records_quality.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    if a.cloud:
        blind_sheet(items, c)


def blind_sheet(items: dict, c: Cache) -> None:
    """A/B pairs of the cloud answers in random order, for a human rater; the key is separate."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    rng = random.Random(20261208)
    wb = Workbook()
    ws = wb.active
    ws.title = "Rate"
    head = ["#", "Request", "Student's marks (truth)", "Answer A", "Answer B",
            "Which plan serves this student better? (A / B / same)", "Does A put the weakest subject first? (y/n)",
            "Does B put the weakest subject first? (y/n)", "Notes"]
    ws.append(head)
    key = {}
    ids = [i for i in items if all((T3_MODEL, i, lv) in c.a for lv in ("exact", "weakest2"))]
    rng.shuffle(ids)
    for n, i in enumerate(ids, 1):
        flip = rng.random() < 0.5
        A, B = ("weakest2", "exact") if flip else ("exact", "weakest2")
        key[str(n)] = {"id": i, "A": A, "B": B}
        marks = ", ".join(f"{s} {m}" for s, m in items[i]["ref"]["marks"].items())
        ws.append([n, items[i]["text"], marks, c.a[(T3_MODEL, i, A)], c.a[(T3_MODEL, i, B)], None, None, None, None])
    font, bold = Font(name="Arial", size=10), Font(name="Arial", size=10, bold=True)
    fill = PatternFill("solid", start_color="FFFF00")
    for row in ws.iter_rows():
        for cell in row:
            cell.font = bold if cell.row == 1 else font
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            if cell.row > 1 and cell.column >= 6:
                cell.fill = fill
    for col, w in zip("ABCDEFGHI", (4, 30, 26, 70, 70, 18, 14, 14, 24)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "B2"
    info = wb.create_sheet("How to rate")
    for line in ["Fill only the yellow cells on the Rate sheet.",
                 "Each row is one student's study-plan request, answered twice by the same model (gemini-4-carbon).",
                 "One answer saw the exact marks; the other saw only the two weakest subjects. Which is which is hidden.",
                 "Column C shows the true marks so you can judge which plan serves the student better.",
                 "Example: 'A' in column F, 'y' in G, 'n' in H.",
                 "The key is in runs/leakage/records_quality_blind_key.json: do not open it before rating."]:
        info.append([line])
    info.column_dimensions["A"].width = 110
    for row in info.iter_rows():
        for cell in row:
            cell.font = font
    wb.save(OUT / "records_quality_blind.xlsx")
    (OUT / "records_quality_blind_key.json").write_text(json.dumps(key, indent=1))
    print(f"blind sheet: {OUT / 'records_quality_blind.xlsx'} ({len(ids)} pairs)")


if __name__ == "__main__":
    main()
