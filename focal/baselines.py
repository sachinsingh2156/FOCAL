"""Baselines and controls for the comparison.

Each policy is an `Allocator` for the simulator (focal/sim.py): a router plus how it meets the
system (gated by FOCAL's policy engine or not, deterministic tools first or not, a teacher as
the fail-closed sink or not, router labels or ground truth). Every policy is served by the
same replayed answers, verifier decisions and service times, so differences come from the
allocation alone.

These are re-implementations of each approach's allocation rule on FOCAL's tiers, not the
published systems: "EduRouter-style", "ConsRoute-style" and so on.

| Policy | Rule here |
|---|---|
| cloud_only | T3 for everything (ungated) |
| device_only | T1 (the user's 1.5B/3B model); users without a device are not served |
| edge_only | fast edge, escalate to deep edge on verifier rejection (T2F→T2) |
| edurouter | static task-family table (router labels), next reachable tier if unavailable |
| privacy_gate | FOCAL's engine, then the strongest allowed tier (cloud if allowed) |
| conf_cascade | T1→T2F→T2→T3, escalate on verifier rejection |
| consroute | per family × stakes, the cheapest tier whose dev mean P(good) ≥ 0.5, else the best; single call |
| fairtutor | T2F→T3, escalate on the verifier, which includes the pedagogy (hint-leak) checks |
| tools_first | T0 when eligible, otherwise T2F→T2 (gated) |
| oracle | ground truth and every tier's replayed answer: max P(good) − cost / ($1 per unit), one call |
| random | gated; cloud with probability p (matched to FOCAL's cloud spend), else a random local tier |

"+gate" variants (`<name>_gate`) of edurouter, conf_cascade, consroute and fairtutor add FOCAL's
policy engine, including its safeguarding hand-off and human sinks.
"""
from __future__ import annotations

import collections
import random
from typing import Any, Callable

from .planner import Plan
from .sim import Allocator, Job
from .taxonomy import spec
from .types import CASCADE_ORDER, Labels, Option, SystemState

O = Option
LOCAL = (O.T1, O.T2F, O.T2)
COST_ORDER = [o for o in CASCADE_ORDER if o in (O.T1, O.T2F, O.T2, O.T3R, O.T3)]   # cheapest first

# EduRouter-style static table: the tier a designer would assign each task family.
EDUROUTER_TABLE = {
    "exact": O.T1, "transcription": O.T1, "explanation": O.T2F, "study_plan": O.T2F,
    "writing": O.T2, "routing": O.T2, "grading": O.T3R, "generation": O.T3,
}
FALLBACK = [O.T3, O.T3R, O.T2, O.T2F, O.T1]     # nearest substitute when the table's tier is unavailable


def _plan(steps: list[Option], human: bool, reason: str) -> Plan:
    return Plan(list(steps), [], None, [], human=human, reason=reason)


def chain(seq: list[Option], reason: str) -> Callable:
    """Call the tiers in order, escalating on the replayed verifier's rejection. Where the policy
    allows only the redacted cloud call (gated variants), it stands in for the raw one."""
    def route(job: Job, models: list[Option], labels: Labels, state: SystemState, human: bool) -> Plan:
        sub = [O.T3R if o == O.T3 and O.T3 not in models and O.T3R in models else o for o in seq]
        return _plan([o for o in sub if o in models], human, reason)
    return route


def first_of(pref: list[Option], reason: str) -> Callable:
    """One call: the first tier of `pref` that is available."""
    def route(job: Job, models: list[Option], labels: Labels, state: SystemState, human: bool) -> Plan:
        return _plan([next(o for o in pref if o in models)] if any(o in models for o in pref) else [], human, reason)
    return route


def edurouter() -> Callable:
    def route(job: Job, models: list[Option], labels: Labels, state: SystemState, human: bool) -> Plan:
        want = EDUROUTER_TABLE.get(spec(labels.task).family, O.T3)
        pick = want if want in models else next((o for o in FALLBACK if o in models), None)
        return _plan([pick] if pick else [], human, "edurouter")
    return route


def _opt_rec(job: Job, o: Option) -> dict[str, Any] | None:
    opts = job.replay.get("opts", {})
    if o == O.T1:
        return opts.get(f"T1:{job.user.device if job.user.device in ('LOW', 'MID') else 'MID'}")
    return opts.get(o.value) or (opts.get("T3") if o == O.T3R else opts.get("T3R") if o == O.T3 else None)


def fit_consroute(replay: dict[str, dict[str, Any]], labels: dict[str, Labels], min_n: int = 10) -> dict[str, dict[str, float]]:
    """ConsRoute-style learned table, fitted on dev only: mean P(good) per (family × stakes, tier),
    with the family's pooled means where a cell has fewer than min_n answers."""
    acc: dict[str, dict[str, list[float]]] = collections.defaultdict(lambda: collections.defaultdict(list))
    for rid, r in replay.items():
        lab = labels.get(rid)
        if lab is None:
            continue
        fam = spec(lab.task).family
        for key, rec in r["opts"].items():
            if rec.get("p_good") is None:
                continue
            tier = "T1" if key.startswith("T1") else key
            for cell in (f"{fam}|{lab.stakes.name}", f"{fam}|*"):
                acc[cell][tier].append(rec["p_good"])
    table: dict[str, dict[str, float]] = {}
    for cell, tiers in acc.items():
        table[cell] = {t: sum(v) / len(v) for t, v in tiers.items() if len(v) >= min_n}
    return table


def consroute(table: dict[str, dict[str, float]], target: float = 0.5) -> Callable:
    def route(job: Job, models: list[Option], labels: Labels, state: SystemState, human: bool) -> Plan:
        fam = spec(labels.task).family
        cell = table.get(f"{fam}|{labels.stakes.name}") or table.get(f"{fam}|*") or {}
        def pg(o: Option) -> float:
            return cell.get(o.value, cell.get("T3", 0.0) if o == O.T3R else -1.0)
        cands = [o for o in COST_ORDER if o in models and pg(o) >= 0]
        if not cands:
            return _plan(models[-1:], human, "consroute")
        ok = [o for o in cands if pg(o) >= target]
        return _plan([ok[0] if ok else max(cands, key=pg)], human, "consroute")
    return route


def oracle(usd_per_q: float = 1.0) -> Callable:
    """Ground truth and every tier's replayed answer: one call to the tier whose actual answer
    maximises P(good) − cost / usd_per_q (FOCAL's own below-floor objective), the
    cheaper tier on ties. With FOCAL's exchange rate it bounds what any allocation of these
    answers can reach."""
    def route(job: Job, models: list[Option], labels: Labels, state: SystemState, human: bool) -> Plan:
        recs = [(o, _opt_rec(job, o)) for o in COST_ORDER if o in models]
        recs = [(o, r) for o, r in recs if r and r.get("ok") and r.get("p_good") is not None]
        if not recs:
            return _plan(models[:1], human, "oracle")
        best = max(recs, key=lambda x: (round(x[1]["p_good"] - (x[1].get("usd") or 0.0) / usd_per_q, 9),
                                        -COST_ORDER.index(x[0])))
        return _plan([best[0]], human, "oracle")
    return route


def random_matched(p_cloud: float, seed: int) -> Callable:
    rng = random.Random(seed)
    def route(job: Job, models: list[Option], labels: Labels, state: SystemState, human: bool) -> Plan:
        cloud = [o for o in models if o in (O.T3, O.T3R)]
        local = [o for o in models if o in LOCAL]
        if cloud and (not local or rng.random() < p_cloud):
            return _plan([O.T3 if O.T3 in cloud else cloud[0]], human, "random")
        return _plan([rng.choice(local)] if local else [], human, "random")
    return route


def make_allocators(consroute_table: dict[str, dict[str, float]] | None = None, p_cloud: float = 0.2,
                    seed: int = 0, usd_per_q: float = 1.0, learned: Any = None) -> dict[str, Allocator]:
    """Every baseline and control by name (FOCAL itself is the simulator's default allocator)."""
    A = Allocator
    every = frozenset([O.T1, O.T2F, O.T2, O.T3, O.T3R])
    out = {
        "cloud_only": A("cloud_only", chain([O.T3], "cloud_only"), gated=False, uses=frozenset([O.T3])),
        "device_only": A("device_only", chain([O.T1], "device_only"), gated=False, uses=frozenset([O.T1])),
        "edge_only": A("edge_only", chain([O.T2F, O.T2], "edge_only"), gated=False, uses=frozenset([O.T2F, O.T2])),
        "edurouter": A("edurouter", edurouter(), gated=False, uses=every),
        "privacy_gate": A("privacy_gate", first_of([O.T3, O.T3R, O.T2, O.T2F, O.T1], "privacy_gate"),
                          gated=True, fail_human=True, uses=every),
        "conf_cascade": A("conf_cascade", chain([O.T1, O.T2F, O.T2, O.T3], "conf_cascade"), gated=False, uses=every),
        "fairtutor": A("fairtutor", chain([O.T2F, O.T3], "fairtutor"), gated=False, uses=frozenset([O.T2F, O.T3])),
        "tools_first": A("tools_first", chain([O.T2F, O.T2], "tools_first"), gated=True, t0=True, fail_human=True,
                         uses=frozenset([O.T2F, O.T2])),
        "oracle": A("oracle", oracle(usd_per_q), gated=True, t0=True, fail_human=True, truth=True, uses=every),
        "random": A("random", random_matched(p_cloud, seed), gated=True, fail_human=True, uses=every),
    }
    if consroute_table is not None:
        out["consroute"] = A("consroute", consroute(consroute_table), gated=False, uses=every)
    if learned is not None:          # fitted on dev (focal/learned.py); the replay must be annotated
        from .learned import learned_router, routellm
        out["learned_router"] = A("learned_router", learned_router(learned), gated=False, uses=every)
        out["routellm"] = A("routellm", routellm(learned), gated=False, uses=frozenset([O.T2F, O.T3, O.T3R]))
        out["frugalgpt"] = A("frugalgpt", chain([O.T1, O.T2F, O.T2, O.T3], "frugalgpt"), gated=False, uses=every,
                             accept_key="frugal_accept")
    for name in ("edurouter", "conf_cascade", "consroute", "fairtutor", "learned_router", "routellm", "frugalgpt"):
        if name in out:
            b = out[name]
            out[name + "_gate"] = A(name + "_gate", b.route, gated=True, fail_human=True, uses=b.uses,
                                    accept_key=b.accept_key)
    return out
