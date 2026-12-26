"""Out-of-sample check of Q against the two blind hand audits.

Fits on the dev audit only, evaluates on the test audit:
1. the unfilled-slot rule (human "usable" on generated documents with and without slots);
2. Q options: both judges, phi4, phi4 + slot rule, plus a per-kind offset or a per-item
   calibration P(human yes | phi4 verdict, item), smoothed toward the answer type;
3. bias of the current Q by answer type, dev vs test;
4. bootstrap 95% CIs on test.
Run: python scripts/audit_out_of_sample.py
"""
import json, re, sys, statistics as st, collections, pathlib, random
sys.path.insert(0, ".")
from scripts.audit_agreement import human_labels
import os
LABELS = os.environ.get("FOCAL_HUMAN_LABELS", "rater1")
from focal.quality import JUDGED_KIND, unfilled_slots
from scripts.judge import answers
# Answer texts from both splits: the audits were drawn on the first split, and the
# template-disjoint re-split (scripts/resplit.py) moved items between splits.
T = {(r["model"], r["id"]): r["text"] for sp in ("dev", "test") for r in answers(sp, None)}
def load(name):
    key = json.load(open(f"runs/quality/hand_audit_{name}.key.json"))
    H = human_labels(name, key)
    out = []
    for n in sorted(H, key=int):
        rec = key[n]; kind = JUDGED_KIND[rec["task"]]
        if (rec["model"], rec["id"]) not in T:      # an exact duplicate dropped by the re-split
            continue
        text = T[(rec["model"], rec["id"])]
        P = dict(rec["verdicts"]["phi4"]); L = rec["verdicts"]["llama3.1:8b"]
        slot = kind == "generation" and bool(unfilled_slots(text))
        Ps = dict(P)
        if slot: Ps["usable"] = False
        out.append(dict(n=f"{name}{n}", id=rec["id"], model=rec["model"], kind=kind, h=H[n], P=P, Ps=Ps, L=L, slot=slot))
    return out
# Fit on audited answers whose item is in the current dev split, evaluate on those in test
# (the same rule as scripts/fit_data.human_calibration(fit_split="dev")).
_dev_ids = {json.loads(l)["id"] for l in open("data/workload/dev.jsonl")}
_test_ids = {json.loads(l)["id"] for l in open("data/workload/test.jsonl")}
_all = load("dev") + load("test")
dev = [r for r in _all if r["id"] in _dev_ids]
test = [r for r in _all if r["id"] in _test_ids]
print(f"audited answers: dev {len(dev)}, test {len(test)} (by current split; {len(_all) - len(dev) - len(test)} on dropped duplicates)")
q = lambda v: sum(v.values()) / len(v)
def ranks(v):
    o = sorted(range(len(v)), key=lambda i: v[i]); r = [0]*len(v); i = 0
    while i < len(o):
        k = i
        while k + 1 < len(o) and v[o[k+1]] == v[o[i]]: k += 1
        for m in range(i, k+1): r[o[m]] = (i + k) / 2
        i = k + 1
    return r
def spear(a, b):
    a, b = ranks(a), ranks(b); ma, mb = st.mean(a), st.mean(b)
    return sum((p-ma)*(q-mb) for p, q in zip(a, b)) / (sum((p-ma)**2 for p in a) * sum((q-mb)**2 for q in b)) ** 0.5

# 1. slot rule out of sample
print("1. SLOT RULE on test generation answers (human usable yes / n):")
for s in (True, False):
    g = [r for r in test if r["kind"] == "generation" and r["slot"] == s]
    print(f"   slots={s!s:5s}: human usable {sum(r['h']['usable'] for r in g)}/{len(g)} | phi4 usable {sum(r['P']['usable'] for r in g)}/{len(g)}")

# 2. calibration fitted on dev: P(human yes | phi4 verdict, item), smoothed toward the kind, then toward all
def fit(rows):
    c = collections.defaultdict(lambda: [0, 0])
    for r in rows:
        for it, hv in r["h"].items():
            pv = r["Ps"][it]
            for k in [(r["kind"], it, pv), (r["kind"], None, pv), (None, None, pv)]:
                c[k][0] += hv; c[k][1] += 1
    def p(kind, it, pv, a=4):
        g = c[(None, None, pv)]; base = (g[0] + 1) / (g[1] + 2)
        kk = c[(kind, None, pv)]; pk = (kk[0] + a * base) / (kk[1] + a)
        ii = c[(kind, it, pv)]; return (ii[0] + a * pk) / (ii[1] + a)
    return p
def kind_offset(rows):
    d = collections.defaultdict(list)
    for r in rows: d[r["kind"]].append(q(r["Ps"]) - q(r["h"]))
    allb = st.mean(x for v in d.values() for x in v)
    return lambda kind: (sum(d[kind]) + 4 * allb) / (len(d[kind]) + 4)
pdev = fit(dev); odev = kind_offset(dev)
opts = {
    "both judges (old Q)": lambda r: (q(r["P"]) + q(r["L"])) / 2,
    "phi4 only": lambda r: q(r["P"]),
    "phi4 + slot rule (current Q)": lambda r: q(r["Ps"]),
    "  + per-kind offset (dev-fit)": lambda r: min(1, max(0, q(r["Ps"]) - odev(r["kind"]))),
    "  + per-item calibration (dev-fit)": lambda r: st.mean(pdev(r["kind"], it, v) for it, v in r["Ps"].items()),
}
models = sorted({r["model"] for r in test})
print("\n2. Q OPTIONS ON TEST (out of sample; calibrations fitted on dev only)")
print(f"   {'option':36s} {'Spearman':>8s} {'MAE':>5s} {'bias':>6s} | " + " ".join(f"{m[:12]:>12s}" for m in models))
hq = [q(r["h"]) for r in test]
print(f"   {'human':36s} {'':>8s} {'':>5s} {'':>6s} | " + " ".join(f"{st.mean(q(r['h']) for r in test if r['model']==m):12.2f}" for m in models))
for name, f in opts.items():
    jq = [f(r) for r in test]
    print(f"   {name:36s} {spear(hq, jq):8.2f} {st.mean(abs(a-b) for a, b in zip(jq, hq)):5.2f} {st.mean(a-b for a, b in zip(jq, hq)):+6.2f} | "
          + " ".join(f"{st.mean(f(r) for r in test if r['model']==m):12.2f}" for m in models))

# 3. bias per kind, dev vs test (current Q)
print("\n3. BIAS OF CURRENT Q (phi4 + slot) vs human, by answer type")
print(f"   {'kind':12s} {'dev n':>5s} {'dev bias':>9s} {'test n':>6s} {'test bias':>9s}")
for k in ["explanation", "hint", "doc_qa", "code", "feedback", "generation", "study_plan"]:
    d = [q(r["Ps"]) - q(r["h"]) for r in dev if r["kind"] == k]; t = [q(r["Ps"]) - q(r["h"]) for r in test if r["kind"] == k]
    m = lambda v: f"{st.mean(v):+9.2f}" if v else f"{'—':>9s}"
    print(f"   {k:12s} {len(d):5d} {m(d)} {len(t):6d} {m(t)}")

rnd = random.Random(0)
print("\n4. BOOTSTRAP 95% CI on test (resampling answers)")
summary = {"n_dev": len(dev), "n_test": len(test), "marks_test": sum(len(r["h"]) for r in test)}
for name, tag in [("phi4 + slot rule (current Q)", "raw"), ("  + per-item calibration (dev-fit)", "calibrated")]:
    f = opts[name]; d = [f(r) - q(r["h"]) for r in test]; a = [abs(x) for x in d]
    bs = sorted(st.mean(rnd.choice(d) for _ in d) for _ in range(2000)); ba = sorted(st.mean(rnd.choice(a) for _ in a) for _ in range(2000))
    print(f"   {name.strip():36s} bias {st.mean(d):+.2f} [{bs[50]:+.2f}, {bs[1949]:+.2f}]  MAE {st.mean(a):.2f} [{ba[50]:.2f}, {ba[1949]:.2f}]")
    summary[tag] = {"bias": [st.mean(d), bs[50], bs[1949]], "mae": [st.mean(a), ba[50], ba[1949]]}
# paired: improvement in abs error
f0, f1 = opts["phi4 + slot rule (current Q)"], opts["  + per-item calibration (dev-fit)"]
diff = [abs(f0(r) - q(r["h"])) - abs(f1(r) - q(r["h"])) for r in test]
bs = sorted(st.mean(rnd.choice(diff) for _ in diff) for _ in range(2000))
print(f"   MAE reduction from calibration {st.mean(diff):+.3f} [{bs[50]:+.3f}, {bs[1949]:+.3f}]")
summary["mae_reduction"] = [st.mean(diff), bs[50], bs[1949]]
summary["labels"] = LABELS
pathlib.Path("runs/quality/audit_out_of_sample" + ("" if LABELS == "rater1" else f"_{LABELS}") + ".json").write_text(json.dumps(summary, indent=1))
