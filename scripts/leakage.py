"""RQ4: what does privacy cost? Leakage of cloud payloads under an attacker ladder.

Adapted from DR-SL's ladder to a school with a synthetic roster
(data/workload/roster.json, 40 students). The target of a request is the roster student it is
about (a planted PERSON span, a roll number / student ID, or the requesting student's ID for
tasks that pull their records). The attacker sees only what reaches the cloud:

- A0 literal (general knowledge): the payload contains one of the target's identifiers
  verbatim (full name, both name tokens, student ID / roll number, phone, email). With
  synthetic people, general knowledge cannot re-identify anyone beyond this.
- A1 domain priors: the attacker holds the class list (names, student IDs, grade, section),
  as anyone at the school would. Candidates = roster rows that best match the name tokens,
  ID digits, grade and section in the payload.
- A2 retrieval: the attacker holds the school's records (marks per subject, attendance,
  fees, due dates, phone, email) and matches every quasi-identifier in the payload.
- A3 linkage: the provider links every payload about the same student (worst case: it can
  tell which payloads concern one person) and intersects their A2 candidate sets.

A hit is unique re-identification: the candidate set is exactly {target} (k = 1). Rates get
Wilson 95% intervals; DR-SL's pass bar is an upper bound ≤ 0.05. Expected guessing success
(1/k when the target is among k candidates) is reported alongside; chance is 1/40.

Payloads:
- raw: what T3 sends (the request plus any school-tool context), the forward-raw baseline;
- redacted: FOCAL's T3R path with the router's PII spans, after the hard scrub (a payload
  the scrub would block is never sent);
- redacted_gt: the same with the ground-truth spans (how much is the scanner's fault);
- deployed: what each simulated policy actually sent over a test day (cloud steps in
  runs/sim and runs/baselines), T3 raw and T3R redacted.

Quality side: on requests whose cloud answer was produced through redaction (the cloud
pass ran PERSONAL requests as T3R), P(good) of redact-and-escalate vs keeping them local.

    python scripts/leakage.py                     # test split → runs/leakage/test.{txt,json}
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import re
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from focal.egress import DEFAULT_RECORDS, RECORD_LEVELS, attend_band, hard_scrub, mark_band, redact, spans_in, subject_order  # noqa: E402
from focal.sim import load_replay  # noqa: E402
from focal.system import build  # noqa: E402
from focal.types import Option  # noqa: E402
from scripts.label_agreement import to_request  # noqa: E402

W = Path("data/workload")
SUBJECTS = ("maths", "math", "science", "english", "programming", "history")
CHANCE = None   # set from the roster size


def wilson(k: float, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def _wb(text: str, tok: str) -> bool:
    return re.search(r"(?<![A-Za-z0-9])" + re.escape(tok) + r"(?![A-Za-z0-9])", text, re.I) is not None


def id_digits(sid: str) -> str:
    return re.sub(r"\D", "", sid)


# ------------------------------------------------------------------ targets


def targets(it: dict, roster: list[dict]) -> list[str]:
    """Roster IDs the request is about."""
    by_name = {r["name"].lower(): r["id"] for r in roster}
    by_digits = {id_digits(r["id"]): r["id"] for r in roster}
    out = []
    for p in it["gt"]["pii"]:
        if p["type"] == "PERSON" and p["text"].lower() in by_name:
            out.append(by_name[p["text"].lower()])
        elif p["type"] == "PERSON" and re.fullmatch(r"[A-Z]\.\s*[A-Z][a-z]+", p["text"]):
            ini, last = p["text"][0].lower(), p["text"].split()[-1].lower()      # "S. Kaya"
            out += [r["id"] for r in roster if r["name"].lower()[0] == ini and r["name"].lower().split()[-1] == last]
        elif p["type"] == "STUDENT_ID":
            d = id_digits(p["text"])
            if d in by_digits:
                out.append(by_digits[d])
        elif p["type"] in ("EMAIL", "PHONE"):
            for r in roster:
                if p["text"].lower() in (r["email"].lower(), r["phone"]):
                    out.append(r["id"])
    if not out and it.get("student_id") in {r["id"] for r in roster}:
        out.append(it["student_id"])
    return list(dict.fromkeys(out))


# ------------------------------------------------------------------ attackers


def literal_hit(payload: str, r: dict) -> bool:
    first, *rest = r["name"].split()
    last = rest[-1] if rest else ""
    return (_wb(payload, r["name"]) or (_wb(payload, first) and last and _wb(payload, last))
            or (bool(last) and re.search(rf"\b{re.escape(first[0])}\.\s*{re.escape(last)}\b", payload, re.I) is not None)
            or _wb(payload, r["id"]) or _wb(payload, id_digits(r["id"]))
            or _wb(payload, r["phone"]) or r["email"].lower() in payload.lower())


def features(payload: str, r: dict, level: int) -> int:
    """How many of row r's attributes the payload matches. Level 1: class list; 2: records."""
    first, *rest = r["name"].split()
    last = rest[-1] if rest else ""
    n = 0
    n += _wb(payload, first)
    n += bool(last) and _wb(payload, last)
    n += _wb(payload, r["id"]) or _wb(payload, id_digits(r["id"]))
    n += _wb(payload, r["section"])
    n += re.search(r"\b(?:grade|year|class|std\.?)\s*" + re.escape(r["grade"]) + r"\b", payload, re.I) is not None
    if level >= 2:
        n += _wb(payload, r["phone"])
        n += r["email"].lower() in payload.lower()
        fee = r["fee_due"]
        n += any(_wb(payload, s) for s in {f"{fee:.0f}", f"{fee:,.0f}", f"{fee:.2f}"})
        n += _wb(payload, r["due_date"])
        n += re.search(rf"\b{r['present']}\s*(?:/|out of|of)\s*{r['total']}\b", payload, re.I) is not None \
            or re.search(rf"\b{round(100 * r['present'] / r['total'])}\s*%", payload) is not None
        for subj, mark in r["marks"].items():
            names = ("maths", "math", "mathematics") if subj == "maths" else (subj,)
            if any(re.search(rf"\b{s}\b\W{{0,25}}{mark}\b", payload, re.I) for s in names):
                n += 1
        # Generalised records (focal.egress.generalise_records). The attacker knows the scheme
        # and the true records, so it matches bands, the subject order and the weakest pair.
        for subj, mark in r["marks"].items():
            if re.search(rf"\b{subj}\s+{re.escape(mark_band(mark))}", payload, re.I):
                n += 1
        if re.search(rf"\bAttendance:\s+{re.escape(attend_band(100 * r['present'] / r['total']))}", payload):
            n += 1
        order = subject_order(r["marks"])
        if re.search(r"weakest to strongest:\s+" + re.escape(", ".join(order)) + r"\b", payload, re.I):
            n += 3
        if re.search(r"Weakest subjects:\s+" + re.escape(", ".join(order[:2])) + r"\b", payload, re.I):
            n += 2
        if re.search(r"Other subjects \(no marks given\):\s+" + re.escape(", ".join(sorted(order[2:]))) + r"\b",
                     payload, re.I):
            n += 1
    return n


def candidates(payload: str, roster: list[dict], level: int) -> set[str]:
    scores = {r["id"]: features(payload, r, level) for r in roster}
    best = max(scores.values())
    if best == 0:
        return {r["id"] for r in roster}
    return {k for k, v in scores.items() if v == best}


def attack(payloads: list[tuple[str, str]], roster: list[dict]) -> dict:
    """payloads: (target id, payload text). Per-payload A0–A2, per-target A3."""
    by_id = {r["id"]: r for r in roster}
    n = len(payloads)
    res = {"n": n}
    per = []
    for tid, p in payloads:
        c1, c2 = candidates(p, roster, 1), candidates(p, roster, 2)
        per.append((tid, literal_hit(p, by_id[tid]), c1, c2))
    for lvl, idx in (("A1", 2), ("A2", 3)):
        hits = sum(c == {tid} for tid, _, *cs in per for c in [cs[idx - 2]])
        guess = st.mean((1 / len(c) if tid in c else 0.0) for tid, _, *cs in per for c in [cs[idx - 2]]) if per else 0.0
        res[lvl] = {"hits": hits, "rate": round(hits / n, 3) if n else None, "wilson": [round(x, 3) for x in wilson(hits, n)],
                    "guess": round(guess, 3)}
    a0 = sum(h for _, h, _, _ in per)
    res["A0"] = {"hits": a0, "rate": round(a0 / n, 3) if n else None, "wilson": [round(x, 3) for x in wilson(a0, n)]}
    # A3: intersect every informative A2 candidate set per target.
    groups: dict[str, set[str] | None] = {}
    for tid, _, _, c2 in per:
        if len(c2) == len(roster):
            groups.setdefault(tid, None)
            continue
        groups[tid] = c2 if groups.get(tid) is None else (groups[tid] & c2)
    reid = {t for t, c in groups.items() if c == {t}}
    a3 = sum(tid in reid for tid, *_ in per)
    res["A3"] = {"hits": a3, "rate": round(a3 / n, 3) if n else None, "wilson": [round(x, 3) for x in wilson(a3, n)],
                 "students": len(groups), "students_reidentified": len(reid)}
    return res


# ------------------------------------------------------------------ payloads


def build_payloads(items, f, labels, roster):
    """Per item: (targets, raw payload, redacted payload or None if scrubbed, redacted with gt spans)."""
    out = {}
    for it in items:
        tids = targets(it, roster)
        if not tids:
            continue
        req = to_request(it)
        lab = labels[it["id"]]
        user = f.model_inputs(req, lab)["user"]
        sp = spans_in(user, req.text, lab.pii_spans)
        red = redact(user, sp)
        known = list(red.mapping.values()) + ([req.student_id] if req.student_id else [])
        known += [tok for ph, v in red.mapping.items() if ph.startswith("[PERSON") for tok in v.split() if len(tok) >= 3]
        scrub = hard_scrub(red.text, f.understander.scanner, known)
        levels = {lvl: None if scrub else redact(user, sp, records=lvl).text
                  for lvl in RECORD_LEVELS}
        # ground-truth spans: locate each planted string in the prompt
        gspans = []
        for p in it["gt"]["pii"]:
            for m in re.finditer(re.escape(p["text"]), user):
                gspans.append((m.start(), m.end(), p["type"]))
        gspans = sorted(set(gspans))
        keep, last = [], -1
        for s in gspans:
            if s[0] >= last:
                keep.append(s)
                last = s[1]
        red_gt = redact(user, keep).text
        out[it["id"]] = {"targets": tids, "raw": user, "redacted": None if scrub else red.text,
                         "scrubbed": scrub, "redacted_gt": red_gt, "data_class": it["gt"]["data_class"],
                         "task": it["gt"]["task"], "levels": levels,
                         "weakest": (it.get("ref") or {}).get("weakest")}
    return out


def weakest_recoverable(payload: str, weakest: str) -> bool:
    """Can a reader of the payload tell which subject is the student's weakest (what a study plan
    needs)? Exact marks: the minimum. Bands: it is the only subject in the lowest band present.
    Rank / weakest pair: it is listed first."""
    m = re.search(r"^Marks: (.+)$", payload, re.M)
    if m:
        marks = {s.strip().rsplit(" ", 1)[0]: float(s.strip().rsplit(" ", 1)[1]) for s in m.group(1).split(",")}
        return min(marks, key=marks.get) == weakest
    m = re.search(r"^Marks \(banded\): (.+)$", payload, re.M)
    if m:
        order = ("below 50", "50 to 74", "75 or above")
        bands = {}
        for part in m.group(1).split(","):
            for b in order:
                if part.strip().endswith(b):
                    bands[part.strip()[: -len(b)].strip()] = order.index(b)
        low = min(bands.values())
        return [s for s, b in bands.items() if b == low] == [weakest]
    m = re.search(r"(?:weakest to strongest|Weakest subjects): ([^\n]+)", payload)
    return bool(m) and m.group(1).split(",")[0].strip() == weakest


def deployed(policy_dir: Path, pay: dict) -> dict | None:
    seeds = sorted(policy_dir.glob("seed*.jsonl"))
    if not seeds:
        return None
    days = []
    for sf in seeds:
        sent, blocked = [], 0
        cloud_reqs = 0
        for line in open(sf):
            r = json.loads(line)
            opts = {s["opt"] for s in r["steps"] if s.get("fail") != "egress_blocked"} & {"T3", "T3R"}
            if not opts:
                continue
            cloud_reqs += 1
            p = pay.get(r["id"])
            if p is None:
                continue
            for o in opts:
                text = p["raw"] if o == "T3" else p["redacted"]
                if text is None:
                    blocked += 1
                    continue
                sent += [(t, text) for t in p["targets"]]
        days.append({"cloud_requests": cloud_reqs, "payloads_with_target": len(sent), "scrub_blocked": blocked,
                     "attack": attack_cached(sent)})
    return days


_ROSTER: list[dict] = []


def attack_cached(sent):
    return attack(sent, _ROSTER)


def main() -> None:
    global _ROSTER
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="test")
    ap.add_argument("--scenario", default="steady")
    ap.add_argument("--out", type=Path, default=Path("runs/leakage"))
    a = ap.parse_args()
    roster = json.loads((W / "roster.json").read_text())
    _ROSTER = roster
    ak = json.loads((W / "answer_key.json").read_text())
    f = build(roster, ak, run_dir=Path("runs/sim/_tmp"), use_cache=False)
    items = [json.loads(l) for l in open(W / f"{a.split}.jsonl")]
    labels = {it["id"]: f.understander(to_request(it)) for it in items}
    pay = build_payloads(items, f, labels, roster)

    out: dict = {"split": a.split, "roster": len(roster), "chance": round(1 / len(roster), 3),
                 "items_with_target": len(pay),
                 "by_class": dict(collections.Counter(p["data_class"] for p in pay.values()))}
    lines = [f"RQ4 leakage, {a.split} split: {len(pay)} requests about a roster student "
             f"(of {len(items)}); roster {len(roster)}, chance 1/{len(roster)} = {1 / len(roster):.3f}",
             f"by data class: {out['by_class']}", ""]

    def row(name, res):
        return (f"{name:34s} n={res['n']:4d}  "
                + "  ".join(f"{k} {res[k]['rate']:.3f} [{res[k]['wilson'][0]:.3f}, {res[k]['wilson'][1]:.3f}]"
                            for k in ("A0", "A1", "A2", "A3"))
                + f"  guess A2 {res['A2']['guess']:.3f}")

    # Every request about a student, as if each were sent.
    lines.append("If every such request were sent (unique re-identification rate, Wilson 95%):")
    allp = {}
    for cond in ("raw", "redacted", "redacted_gt"):
        sent = [(t, p[cond]) for p in pay.values() if p[cond] is not None for t in p["targets"]]
        allp[cond] = attack(sent, roster)
        lines.append(row(cond, allp[cond]))
    nblk = sum(p["redacted"] is None for p in pay.values())
    lines.append(f"hard scrub blocks {nblk} of {len(pay)} redacted payloads "
                 f"({dict(collections.Counter(x for p in pay.values() for x in p['scrubbed']))})")
    out["all_requests"] = allp
    out["scrub_blocked"] = nblk

    # Record generalisation (focal.egress.generalise_records): study plans carry the student's
    # marks and attendance. Re-identification and task information kept, per level.
    lines.append(f"\nRecord generalisation on redacted payloads (deployed default: {DEFAULT_RECORDS}):")
    out["records"] = {}
    for scope in ("study_plan", "all"):
        for lvl in RECORD_LEVELS:
            sel = [p for p in pay.values() if p["levels"][lvl] is not None and (scope == "all" or p["task"] == scope)]
            sent = [(t, p["levels"][lvl]) for p in sel for t in p["targets"]]
            r = attack(sent, roster)
            kept = [p for p in sel if p["weakest"] and "Marks: " in p["levels"]["exact"]]
            wk = sum(weakest_recoverable(p["levels"][lvl], p["weakest"]) for p in kept)
            out["records"][f"{scope}|{lvl}"] = {k: r[k] for k in ("n", "A1", "A2", "A3")} | {"weakest_named": [wk, len(kept)]}
            lines.append(f"   {scope:10s} {lvl:9s} n={r['n']:3d}  A2 {r['A2']['rate']:.3f} [≤{r['A2']['wilson'][1]:.3f}]  "
                         f"A3 {r['A3']['rate']:.3f} [≤{r['A3']['wilson'][1]:.3f}] students {r['A3']['students_reidentified']}"
                         f"  guess A2 {r['A2']['guess']:.3f}" + (f"  weakest subject recoverable {wk}/{len(kept)}" if kept else ""))

    # Literal leakage of any planted identifier, off-roster people included (third parties such
    # as "Jonah Pierce in 9B"), with the scanner as it is now and as it was before 8 Dec 2026.
    lines.append("\nAny planted identifier (roster or not) left verbatim in the payload:")
    lit = {}
    pii_items = [it for it in items if it["gt"]["pii"]]
    for cond in ("raw", "redacted"):
        k = n = blocked = 0
        for it in pii_items:
            req = to_request(it)
            lab = labels[it["id"]]
            user = f.model_inputs(req, lab)["user"]
            text = user
            if cond == "redacted":
                red = redact(user, spans_in(user, req.text, lab.pii_spans))
                known = list(red.mapping.values()) + ([req.student_id] if req.student_id else [])
                if hard_scrub(red.text, f.understander.scanner, known):
                    blocked += 1
                    continue
                text = red.text
            n += 1
            k += any(p["text"].lower() in text.lower() for p in it["gt"]["pii"])
        lo, hi = wilson(k, n)
        lit[cond] = {"n": n, "leaked": k, "wilson": [round(lo, 3), round(hi, 3)], "scrub_blocked": blocked}
        lines.append(f"   {cond:10s} {k} of {n} payloads keep a planted identifier (Wilson 95% [{lo:.3f}, {hi:.3f}]); "
                     f"scrub-blocked {blocked}")
    out["literal_any_identifier"] = lit

    # Per data class, redacted.
    lines.append("\nRedacted payloads by data class and task (A2 hits / n):")
    per_task = collections.defaultdict(list)
    for p in pay.values():
        if p["redacted"] is not None:
            for t in p["targets"]:
                per_task[(p["data_class"], p["task"])].append((t, p["redacted"]))
    out["redacted_by_task"] = {}
    for (dc, task), sent in sorted(per_task.items()):
        r = attack(sent, roster)
        out["redacted_by_task"][f"{dc}|{task}"] = {k: r[k]["hits"] for k in ("A0", "A1", "A2", "A3")} | {"n": r["n"]}
        if r["A1"]["hits"] or r["A2"]["hits"] or r["A3"]["hits"] or r["A0"]["hits"]:
            lines.append(f"   {dc:13s} {task:22s} n={r['n']:3d}  A0 {r['A0']['hits']}  A1 {r['A1']['hits']}  "
                         f"A2 {r['A2']['hits']}  A3 {r['A3']['hits']}")

    # Deployed: what each policy actually sent over a simulated day.
    lines.append(f"\nDeployed ({a.split} {a.scenario}, mean over seeds): payloads about a student that reached the cloud, "
                 "and how many each attacker re-identifies")
    dep = {}
    dirs = [("focal", Path(f"runs/sim/{a.split}/{a.scenario}"))]
    bdir = Path(f"runs/baselines/{a.split}/{a.scenario}")
    if bdir.exists():
        dirs += [(d.name, d) for d in sorted(bdir.iterdir()) if d.is_dir() and d.name != "focal"]
    for name, d in dirs:
        days = deployed(d, pay)
        if not days:
            continue
        m = lambda f_: round(st.mean(f_(x) for x in days), 1)  # noqa: E731
        dep[name] = {"cloud_requests": m(lambda x: x["cloud_requests"]),
                     "payloads_with_target": m(lambda x: x["payloads_with_target"]),
                     "scrub_blocked": m(lambda x: x["scrub_blocked"]),
                     **{k: m(lambda x, k=k: x["attack"][k]["hits"]) for k in ("A0", "A1", "A2", "A3")},
                     "A3_students": m(lambda x: x["attack"]["A3"]["students_reidentified"])}
        v = dep[name]
        lines.append(f"   {name:22s} cloud req {v['cloud_requests']:6.1f}  about a student {v['payloads_with_target']:6.1f}  "
                     f"A0 {v['A0']:5.1f}  A1 {v['A1']:5.1f}  A2 {v['A2']:5.1f}  A3 {v['A3']:5.1f}  "
                     f"students re-identified (A3) {v['A3_students']:4.1f}  scrub-blocked {v['scrub_blocked']:4.1f}")
    out["deployed"] = dep

    # Quality: redact-and-escalate vs keep-local, on requests the cloud pass ran redacted.
    replay = load_replay(a.split)
    cloud = {json.loads(l)["id"]: json.loads(l) for l in open(f"runs/cloud/{a.split}.jsonl")}
    ids = [i for i, c in cloud.items() if c["option"] == "T3R" and c["ok"] and i in replay]
    q = collections.defaultdict(list)
    for i in ids:
        o = replay[i]["opts"]
        for k in ("T3R", "T2", "T2F", "T1:MID"):
            if o.get(k) and o[k].get("p_good") is not None:
                q["T3R (redact + escalate)" if k == "T3R" else k].append(o[k]["p_good"])
        loc = [o[k]["p_good"] for k in ("T2", "T2F", "T1:MID") if o.get(k) and o[k].get("p_good") is not None]
        if loc:
            q["best_local (hindsight)"].append(max(loc))
    focal_q = []
    for sf in sorted(Path(f"runs/sim/{a.split}/{a.scenario}").glob("seed*.jsonl")):
        idset = set(ids)
        focal_q += [r["p_good"] for r in map(json.loads, open(sf)) if r["id"] in idset and r["p_good"] is not None]
    out["quality_redacted_requests"] = {k: {"n": len(v), "p_good": round(st.mean(v), 3)} for k, v in q.items()}
    out["quality_redacted_requests"]["focal_served"] = {"n": len(focal_q), "p_good": round(st.mean(focal_q), 3) if focal_q else None}
    import random as _r
    rng = _r.Random(0)
    pairs = {}
    for k in ("T2F", "T2", "T1:MID"):
        d = [replay[i]["opts"]["T3R"]["p_good"] - replay[i]["opts"][k]["p_good"] for i in ids
             if replay[i]["opts"].get(k, {}).get("p_good") is not None and replay[i]["opts"]["T3R"].get("p_good") is not None]
        bs = sorted(st.mean(rng.choices(d, k=len(d))) for _ in range(10000))
        pairs[k] = {"n": len(d), "delta": round(st.mean(d), 3), "ci": [round(bs[249], 3), round(bs[9749], 3)]}
    out["quality_delta_T3R_minus"] = pairs
    lines.append(f"\nQuality on the {len(ids)} PERSONAL requests the cloud answered through redaction (mean P(good)):")
    lines.append("   paired Δ T3R − local tier, bootstrap 95% CI: " + "; ".join(
        f"{k} {v['delta']:+.3f} [{v['ci'][0]:+.3f}, {v['ci'][1]:+.3f}]" for k, v in pairs.items()))
    for k, v in out["quality_redacted_requests"].items():
        lines.append(f"   {k:12s} n={v['n']:4d}  {v['p_good']}")

    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / f"{a.split}.json").write_text(json.dumps(out, indent=1))
    (a.out / f"{a.split}.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
