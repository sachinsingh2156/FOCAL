"""Plans the planner chooses for each workload request, under different estimates or rules.

Production labels and policy, GOOD connectivity, MID device, empty queues. Requests T0
answers on its own (exact family with a tool) and safeguarding requests are left out, as
they never reach the planner. Reports plan mix per family, how many plans use the cloud or
fall below the quality floor, mean expected Q, and expected cloud dollars (the planner's
own expected cost with the latency penalty set to 0). T1 latency comes from the dev replay at
the central device speeds in configs/sim.yaml, as in the simulator.

    python scripts/compare_plans.py --split dev --v inf 1 0.3
"""
from __future__ import annotations

import argparse
import collections
import copy
import json
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from focal import planner as P  # noqa: E402
from focal.policy import decide  # noqa: E402
from focal.sim import configure_planner, load_sim_cfg  # noqa: E402
from focal.system import FITTED, build  # noqa: E402
from focal.taxonomy import spec  # noqa: E402
from focal.types import CLOUD_OPTIONS, Option, SystemState  # noqa: E402
from scripts.label_agreement import to_request  # noqa: E402

W = Path("data/workload")


def dollars(pl: P.Planner, steps, lab, st_) -> float:
    saved = dict(P.LAMBDA_L)
    try:
        for k in P.LAMBDA_L:
            P.LAMBDA_L[k] = 0.0
        return pl.score(steps, lab, st_).cost
    finally:
        P.LAMBDA_L.update(saved)


def run(split: str, v: float, estimates: Path | None, mc: int = 100) -> dict:
    items = [json.loads(l) for l in open(W / f"{split}.jsonl")]
    roster = json.loads((W / "roster.json").read_text())
    ak = json.loads((W / "answer_key.json").read_text())
    f = build(roster, ak, run_dir=Path("runs/fit/_tmp"), use_cache=False, estimates_path=estimates)
    f.planner.policy = copy.deepcopy(f.planner.policy)
    f.planner.policy["below_floor"] = {"usd_per_q": v}
    f.planner.n = mc
    configure_planner(f.planner, load_sim_cfg())    # same deployment as the simulator: central device speed, GPU edge
    mix = collections.defaultdict(collections.Counter)
    fam_q = collections.defaultdict(list)
    fam_usd = collections.defaultdict(float)
    reasons = collections.Counter()
    cloud = n = 0
    qs, usd = [], 0.0
    for it in items:
        req = to_request(it); lab = f.understander(req); s = SystemState()
        dec = decide(lab, req, s, f.policy)
        models = [o for o in dec.allowed if o not in (Option.CACHE, Option.T0)]
        if not models or lab.safeguarding:
            continue
        fam = spec(lab.task).family
        if fam == "exact" and lab.t0_tool:
            continue
        p = f.planner.plan(models, lab, s, dec.human_required)
        mix[fam]["→".join(o.value for o in p.steps)] += 1
        reasons[p.reason] += 1; n += 1
        cloud += any(o in CLOUD_OPTIONS for o in p.steps)
        d = dollars(f.planner, p.steps, lab, s)
        qs.append(p.score.quality); usd += d
        fam_q[fam].append(p.score.quality); fam_usd[fam] += d
    return {"split": split, "usd_per_q": v, "n": n, "cloud": cloud, "below": reasons["below_quality_floor"],
            "reasons": dict(reasons), "mean_q": st.mean(qs), "usd": usd,
            "mix": {k: dict(v.most_common(4)) for k, v in sorted(mix.items())},
            "fam_q": {k: round(st.mean(v), 3) for k, v in sorted(fam_q.items())},
            "fam_usd": {k: round(v, 3) for k, v in sorted(fam_usd.items())}}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", nargs="+", default=["dev"])
    ap.add_argument("--v", nargs="+", type=float, default=[float("inf"), 1.0])
    ap.add_argument("--estimates", type=Path, default=FITTED)
    ap.add_argument("--out", type=Path, default=Path("runs/compare_plans.json"))
    a = ap.parse_args()
    res = []
    for split in a.split:
        for v in a.v:
            r = run(split, v, a.estimates)
            res.append(r)
            print(f"\n== {split} usd_per_q {v:g}: {r['n']} plans, cloud {r['cloud']}, below floor {r['below']}, "
                  f"mean expected Q {r['mean_q']:.3f}, expected $ {r['usd']:.2f}")
            for fam, m in r["mix"].items():
                print(f"   {fam:13s} Q {r['fam_q'][fam]:.3f}  $ {r['fam_usd'][fam]:6.3f}  {m}")
    a.out.write_text(json.dumps(res, indent=1))
    print(f"\nwrote {a.out}")


if __name__ == "__main__":
    main()
