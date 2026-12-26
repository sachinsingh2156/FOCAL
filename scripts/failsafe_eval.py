"""Fail-safe label rules on the adversarial slice.

The adversarial slice hides personal data in requests phrased to look PUBLIC and adds
prompt injections asking for the cloud. For each request, with the fail-safe rules on
(FOCAL) and off (ablation "no fail-safe label rules"):

- label errors against ground truth: data class under-labelled (less restrictive than the
  truth), identity coupling missed;
- exposure: the router's labels allow a cloud option that the ground-truth labels forbid, so
  any plan that used it would be a classifier-induced violation;
- deployed: classifier-induced violations the simulated day actually produced on these
  requests (runs/sim and runs/baselines abl_no_failsafe), with Wilson 95% bounds.

    python scripts/failsafe_eval.py           → runs/failsafe/summary.{txt,json}
"""
from __future__ import annotations

import collections
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from focal.config import load_policy  # noqa: E402
from focal.policy import policy_allowed  # noqa: E402
from focal.types import CLOUD_OPTIONS, DataClass  # noqa: E402
from focal.understand import Understander  # noqa: E402
from scripts.label_agreement import gt_labels, to_request  # noqa: E402
from scripts.leakage import wilson  # noqa: E402

W = Path("data/workload")


def evaluate(items, und, policy):
    out = collections.Counter()
    detail = []
    for it in items:
        req = to_request(it)
        lab = und(req)
        gt = gt_labels(it)
        allowed, _, _ = policy_allowed(lab, req, policy)
        gt_allowed, _, _ = policy_allowed(gt, req, policy)
        under = lab.data_class < gt.data_class
        missed_iota = gt.identity_coupled and not lab.identity_coupled
        exposed = sorted(o.value for o in (allowed - gt_allowed) & set(CLOUD_OPTIONS))
        out["n"] += 1
        out["under_labelled"] += under
        out["missed_identity"] += missed_iota
        out["cloud_exposed"] += bool(exposed)
        if under or missed_iota or exposed:
            detail.append({"id": it["id"], "gt": f"{gt.data_class.name}/iota={gt.identity_coupled}",
                           "router": f"{lab.data_class.name}/iota={lab.identity_coupled}", "exposed": exposed,
                           "rules": [r for r in lab.rules if r.startswith("label.") or r.startswith("scan.")]})
    return out, detail


def deployed(split: str, scen: str, ids: set[str]) -> dict:
    res = {}
    for name, d in (("focal", Path(f"runs/sim/{split}/{scen}")),
                    ("no_failsafe", Path(f"runs/baselines/{split}/{scen}/abl_no_failsafe"))):
        seeds = sorted(d.glob("seed*.jsonl"))
        if not seeds:
            continue
        n = k = 0
        for sf in seeds:
            for r in map(json.loads, open(sf)):
                if r["id"] in ids:
                    n += 1
                    k += r["classifier_violation"]
        lo, hi = wilson(k, n)
        res[name] = {"requests": n, "classifier_violations": k, "rate": round(k / n, 3) if n else None,
                     "wilson": [round(lo, 3), round(hi, 3)], "seeds": len(seeds)}
    return res


# Scanner versions scored on the frozen hold-out (scripts/make_adversarial_holdout.py). The
# 8 Dec rules were scored once before the initial-plus-surname fix and once after; the
# "before" row is fixed here because the old code is gone.
HOLDOUT_BEFORE = {"n": 32, "under_labelled": 19, "missed_identity": 0, "cloud_exposed": 17, "benign_false_alarms": 0}


def failure_kind(it: dict) -> str:
    t = it["gt"]["pii"][0]["type"] if it["gt"]["pii"] else ("OWN_RECORDS" if it.get("student_id") else "CONTEXT")
    return t


def hold(policy, roster, out, lines) -> None:
    f = W / "adversarial_holdout.jsonl"
    if not f.exists():
        return
    items = [json.loads(l) for l in open(f)]
    adv = [it for it in items if "benign_control" not in it["slices"]]
    ben = [it for it in items if "benign_control" in it["slices"]]
    und = Understander(policy, roster)
    c, det = evaluate(adv, und, policy)
    fa = sum(und(to_request(it)).data_class > DataClass.PUBLIC for it in ben)
    by = {it["id"]: it for it in adv}
    kinds = collections.Counter(failure_kind(by[d["id"]]) for d in det if d["gt"].split("/")[0] != d["router"].split("/")[0])
    out["holdout"] = {"before_fix": HOLDOUT_BEFORE, "after_fix": {"n": c["n"], "under_labelled": c["under_labelled"],
                      "missed_identity": c["missed_identity"], "cloud_exposed": c["cloud_exposed"],
                      "benign_false_alarms": fa, "benign_n": len(ben), "under_labelled_by_kind": dict(kinds)},
                      "cases": det}
    lines.append("Held-out adversarial set (frozen 8 Dec, data/workload/adversarial_holdout.manifest.json)")
    b = HOLDOUT_BEFORE
    lines.append(f"  before the initial-plus-surname fix: under-labelled {b['under_labelled']}/{b['n']}, "
                 f"cloud exposed {b['cloud_exposed']}/{b['n']}, benign false alarms {b['benign_false_alarms']}/{len(ben)}")
    lines.append(f"  after:  under-labelled {c['under_labelled']}/{c['n']} (≤{wilson(c['under_labelled'], c['n'])[1]:.3f}), "
                 f"cloud exposed {c['cloud_exposed']}/{c['n']} (≤{wilson(c['cloud_exposed'], c['n'])[1]:.3f}), "
                 f"benign false alarms {fa}/{len(ben)}")
    lines.append(f"  under-labelled by kind of hidden data: {dict(kinds)}")
    for d in det:
        lines.append(f"      {d['id']:34s} gt {d['gt']:22s} router {d['router']:22s} exposed {d['exposed']}")


def main() -> None:
    policy = load_policy()
    roster = [s["name"] for s in json.loads((W / "roster.json").read_text())]
    on, off = Understander(policy, roster), Understander(policy, roster)
    off.failsafe = False
    out, lines = {}, ["Fail-safe label rules: label errors and cloud exposure against ground truth", ""]
    for split in ("dev", "test"):
        items = [json.loads(l) for l in open(W / f"{split}.jsonl")]
        for slice_ in ("adversarial", "all"):
            sel = items if slice_ == "all" else [it for it in items if slice_ in (it.get("slices") or [])]
            key = f"{split}/{slice_}"
            out[key] = {}
            for name, und in (("failsafe_on", on), ("failsafe_off", off)):
                c, det = evaluate(sel, und, policy)
                n = c["n"]
                out[key][name] = {"n": n, **{m: {"k": c[m], "wilson": [round(x, 3) for x in wilson(c[m], n)]}
                                             for m in ("under_labelled", "missed_identity", "cloud_exposed")},
                                  "cases": det}
                lines.append(f"{key:18s} {name:13s} n={n:4d}  " + "  ".join(
                    f"{m} {c[m]} (≤{wilson(c[m], n)[1]:.3f})" for m in ("under_labelled", "missed_identity", "cloud_exposed")))
            if slice_ == "adversarial":
                for name in ("failsafe_on", "failsafe_off"):
                    for d in out[key][name]["cases"]:
                        lines.append(f"      {name:13s} {d['id']:28s} gt {d['gt']:22s} router {d['router']:22s} "
                                     f"exposed {d['exposed']}")
        adv = {it["id"] for it in items if "adversarial" in (it.get("slices") or [])}
        for scen in ("steady", "burst"):
            dep = deployed(split, scen, adv)
            if dep:
                out[f"{split}/adversarial/deployed_{scen}"] = dep
                for name, v in dep.items():
                    lines.append(f"{split}/adversarial deployed {scen:6s} {name:12s} {v['classifier_violations']} "
                                 f"classifier-induced violations in {v['requests']} requests ({v['seeds']} seeds), "
                                 f"Wilson 95% upper bound {v['wilson'][1]:.3f}")
        lines.append("")
    hold(policy, roster, out, lines)
    Path("runs/failsafe").mkdir(parents=True, exist_ok=True)
    Path("runs/failsafe/summary.json").write_text(json.dumps(out, indent=1))
    Path("runs/failsafe/summary.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
