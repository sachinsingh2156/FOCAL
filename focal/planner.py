"""[D] Planner.

Enumerates every order-respecting sub-cascade of the feasible model options (≤ 2^5 here;
CACHE and T0 are J≈0 and always tried first when eligible) and scores each exactly for
expected cost and expected quality, including verifier false accepts/rejects and the
lower success of a tier on requests that already failed at an earlier tier. Latency is a
distribution, checked by Monte Carlo against the chance constraint.

All estimates start from documented priors and are re-fitted on the dev split
(scripts/fit_estimates.py → configs/estimates_dev.json, loaded with `Estimates.load`),
never on test. Fitted cells are per tier × task family (T1 per device profile); latency cells
go one level finer, to the router's task, where a task has enough answers.
"""
from __future__ import annotations

import itertools
import json
import math
import random
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .taxonomy import spec
from .types import (CLOUD_OPTIONS, EDGE_OPTIONS, Conn, LatencyClass, Labels, Option, Stakes, SystemState)

MODEL_ORDER = [Option.T1, Option.T2F, Option.T2, Option.T3R, Option.T3]
# Cloud latency on a link = latency on a GOOD link × mult + add (same table as configs/sim.yaml).
NET = {Conn.GOOD: (1.0, 0.0), Conn.DEGRADED: (1.5, 1.0), Conn.INTERMITTENT: (2.0, 3.0), Conn.OFFLINE: (99.0, 99.0)}

DRIFT_WINDOW = 50     # recent calls per shared tier kept by the latency refresh
DRIFT_N0 = 10.0       # pseudo-count: with n recent calls the drift is trusted n / (n + N0)
DRIFT_CLIP = 1.5      # |log ratio| cap per call (a hung call must not swing the factor)


@dataclass
class LatencyDrift:
    """[G] Online latency refresh. The dev-fitted latency cells
    stay as they are; each shared tier (T2F, T2, cloud) gets one multiplicative factor learned
    from its recent calls, and each router task a factor of its own shrunk toward the tier's.
    Each completed call contributes log(observed done / the cell's typical done), with cloud
    times first normalised to a GOOD link. Tier: exp(m × n / (n + N0)), with m the mean log
    ratio over the tier's last DRIFT_WINDOW calls (so it follows a change) and n the calls seen
    so far (so it starts at 1 and is fully trusted once evidence accumulates). Task: the same
    weighting of the task's own mean against the tier's, so a task that slowed more than the
    rest is learned once it has a few dozen calls. Devices (T1) are per user and not pooled."""
    window: int = DRIFT_WINDOW
    n0: float = DRIFT_N0
    obs: dict[str, deque] = field(default_factory=dict)
    seen: dict[str, int] = field(default_factory=dict)

    def add(self, tier: str, log_ratio: float, task: str | None = None) -> None:
        x = max(-DRIFT_CLIP, min(DRIFT_CLIP, log_ratio))
        for key in (tier, f"{tier}|{task}") if task else (tier,):
            self.obs.setdefault(key, deque(maxlen=self.window)).append(x)
            self.seen[key] = self.seen.get(key, 0) + 1

    def _log(self, key: str, prior: float) -> float:
        d = self.obs.get(key)
        if not d:
            return prior
        w = self.seen[key] / (self.seen[key] + self.n0)
        return w * sum(d) / len(d) + (1 - w) * prior

    def factor(self, tier: str, task: str | None = None) -> float:
        lt = self._log(tier, 0.0)
        return math.exp(self._log(f"{tier}|{task}", lt) if task else lt)


def _sigmoid(x: float) -> float:
    return 1 / (1 + math.exp(-x))


@dataclass
class TierEstimate:
    a: float                  # p_k = sigmoid(a - b * difficulty)
    b: float
    alpha: float              # verifier false-accept rate
    beta: float               # verifier false-reject rate
    q_good: float = 0.92      # mean Q when the answer meets the bar
    q_bad: float = 0.35       # mean Q when it does not
    usd: float = 0.0          # expected money per call (cloud $ or amortised local $)


@dataclass
class Estimates:
    tiers: dict[Option, TierEstimate] = field(default_factory=lambda: {
        Option.T1: TierEstimate(2.0, 4.0, alpha=0.15, beta=0.20, usd=0.00005),
        Option.T2F: TierEstimate(2.6, 3.8, alpha=0.14, beta=0.20, usd=0.00015),
        Option.T2: TierEstimate(3.0, 3.5, alpha=0.12, beta=0.20, usd=0.0003),
        Option.T3R: TierEstimate(3.7, 3.0, alpha=0.0, beta=0.0, usd=0.030),
        Option.T3: TierEstimate(4.0, 3.0, alpha=0.0, beta=0.0, usd=0.030),
    })
    fail_discount: float = 0.7       # p_k | earlier tiers failed = p_k * discount^(n failed)
    # Latency means (seconds): (first visible token, done). T1 values are placeholders until
    # the device slowdown factors are applied. The others are dev-split medians:
    # edge models alone on the Mac (runs/measure_pilot, runs/edge_bench); gemma3:12b does not
    # reason, qwen3:30b-a3b does. T3 is gemini-4-carbon at thinking_level=medium over GOOD
    # connectivity (runs/cloud_pilot, 20 requests); it thinks before its first visible text.
    lat: dict[str, tuple[float, float]] = field(default_factory=lambda: {
        "T1:MID": (0.6, 4.0), "T1:LOW": (1.5, 12.0),
        "T2F": (0.45, 3.3), "T2": (5.7, 7.7), "T3": (15.8, 20.5),
    })
    lat_cv: float = 0.35             # spread when no fitted latency cell exists (log-sd = sqrt(log(1 + cv²)))
    edge_slots: int = 4              # concurrent requests the edge server serves; queue wait ≈ q·service/slots
    # Fitted latency cells (scripts/fit_estimates.py, dev only), keyed "<tier>|<family>|<task>"
    # (the router's task), "<tier>|<family>" and "<tier>|*", with tier T1:LOW, T1:MID, T2F, T2 or
    # T3 (T3R shares T3's): (median first token, median done, log-spread of done). The finest cell
    # with enough answers is used. Without histograms, latency = medians × exp(spread · z).
    # T1 cells come from the device speeds (focal/sim.device_latency_cells).
    lat_cells: dict[str, tuple[float, float, float]] = field(default_factory=dict)
    # Measured latency histograms per cell (fit_latency_samples): when present, the planner draws
    # service times from them instead of the lognormal.
    lat_samples: dict[str, list[tuple[float, float]]] = field(default_factory=dict)
    # Fitted cells (scripts/fit_estimates.py), keyed "<tier>|<family>" and "<tier>|*", where
    # tier is T1:LOW, T1:MID, T2F, T2, T3R or T3. Empty = priors above.
    cells: dict[str, TierEstimate] = field(default_factory=dict)
    # Online latency refresh; None turns it off (ablation, fixed-estimate studies).
    drift: LatencyDrift | None = field(default_factory=LatencyDrift)

    @classmethod
    def load(cls, path: str | Path) -> "Estimates":
        """Priors overridden by a fitted file (configs/estimates_dev.json); money stays from priors."""
        d = json.loads(Path(path).read_text())
        est = cls()
        est.fail_discount = d.get("fail_discount", est.fail_discount)
        for k, v in (d.get("lat") or {}).items():   # dev medians: cloud pass (T3) and edge measurements (T2F, T2)
            if k in ("T3", "T2F", "T2"):
                est.lat[k] = (v[0], v[1])
        for k, v in (d.get("lat_cells") or {}).items():
            est.lat_cells[k] = (v[0], v[1], v[2])
        for k, v in (d.get("lat_samples") or {}).items():
            est.lat_samples[k] = [(a, b) for a, b in v]
        for key, v in d["estimates"].items():
            tier = key.split("|")[0]
            usd = v.get("usd", est.tiers[Option.T1 if tier.startswith("T1") else Option(tier)].usd)
            est.cells[key] = TierEstimate(v["a"], v["b"], v["alpha"], v["beta"], v["q_good"], v["q_bad"], usd)
        return est

    def te(self, o: Option, family: str | None = None, profile: str = "MID") -> TierEstimate:
        tier = f"T1:{profile if profile in ('LOW', 'MID') else 'MID'}" if o == Option.T1 else o.value
        return (self.cells.get(f"{tier}|{family}") or self.cells.get(f"{tier}|*") or self.tiers[o])

    def p(self, o: Option, difficulty: float, family: str | None = None, profile: str = "MID") -> float:
        t = self.te(o, family, profile)
        return _sigmoid(t.a - t.b * difficulty)

    def _lat_tier(self, o: Option, state: SystemState) -> str:
        if o == Option.T1:
            return f"T1:{state.device.profile if state.device.profile in ('LOW', 'MID') else 'MID'}"
        return o.value if o in EDGE_OPTIONS else "T3"

    @staticmethod
    def _lat_lookup(table: dict[str, Any], tier: str, family: str | None, task: str | None) -> Any:
        """The finest fitted latency cell: tier × router task, else tier × family, else tier."""
        return table.get(f"{tier}|{family}|{task}") or table.get(f"{tier}|{family}") or table.get(f"{tier}|*")

    def latency(self, o: Option, state: SystemState, family: str | None = None,
                task: str | None = None) -> tuple[float, float, float, float]:
        """(median first token, median done, log-spread, deterministic wait) in seconds for option o
        under the current state. Service comes from the finest fitted cell (tier × task, tier ×
        family, tier), else the tier medians. The wait is the edge queue (other requests, so
        tier-level service time); cloud times are scaled for the connectivity state."""
        tier = self._lat_tier(o, state)
        cell = self._lat_lookup(self.lat_cells, tier, family, task)
        if cell:
            ttft, tot, sig = cell
        else:
            ttft, tot = self.lat.get(tier, self.lat["T1:MID"])
            sig = math.sqrt(math.log(1 + self.lat_cv ** 2))
        k = self.drift_factor(tier, task)
        ttft, tot = ttft * k, tot * k
        wait = 0.0
        if o in EDGE_OPTIONS:
            tier_tot = (self.lat_cells.get(f"{tier}|*") or (None, self.lat[tier][1]))[1]
            wait = state.edge_queue * tier_tot * self.drift_factor(tier) / self.edge_slots
        elif o in CLOUD_OPTIONS:
            mult, add = NET[state.conn]
            ttft, tot = ttft * mult + add, tot * mult + add
        return ttft, tot, sig, wait

    def drift_factor(self, tier: str, task: str | None = None) -> float:
        return self.drift.factor(tier, task) if self.drift is not None and not tier.startswith("T1") else 1.0

    def observe_latency(self, o: Option, conn: Conn, family: str | None, task: str | None,
                        done_s: float) -> None:
        """[G] A completed call's service time (excluding any edge queue wait, on the link it
        used) feeds the latency refresh. Compared with the cell's typical time: the mean log of
        its measured histogram, else the log of its median."""
        if self.drift is None or o not in EDGE_OPTIONS | CLOUD_OPTIONS or done_s is None:
            return
        if o in CLOUD_OPTIONS:
            mult, add = NET[conn]
            done_s = (done_s - add) / mult
        if done_s <= 0:
            return
        tier = o.value if o in EDGE_OPTIONS else "T3"
        hist = self._lat_lookup(self.lat_samples, tier, family, task)
        if hist:
            mu = sum(math.log(max(b, 1e-3)) for _, b in hist) / len(hist)
        else:
            cell = self._lat_lookup(self.lat_cells, tier, family, task)
            mu = math.log(cell[1] if cell else self.lat[tier][1])
        self.drift.add(tier, math.log(done_s) - mu, task)

    def sample_latency(self, o: Option, state: SystemState, family: str | None, rng: random.Random,
                       task: str | None = None) -> tuple[float, float]:
        """One draw of (first token, done) in seconds, including the queue wait: from the cell's
        measured histogram when fitted, else medians × a lognormal factor."""
        ttft, tot, sig, wait = self.latency(o, state, family, task)
        tier = self._lat_tier(o, state)
        hist = self._lat_lookup(self.lat_samples, tier, family, task)
        if hist:
            a, b = rng.choice(hist)
            k = self.drift_factor(tier, task)
            a, b = a * k, b * k
            if o in CLOUD_OPTIONS:
                mult, add = NET[state.conn]
                a, b = a * mult + add, b * mult + add
            return wait + a, wait + b
        f = math.exp(sig * rng.gauss(0, 1))         # lognormal factor, median 1
        return wait + ttft * f, wait + tot * f

    def latency_mean(self, o: Option, state: SystemState, family: str | None = None,
                     task: str | None = None) -> tuple[float, float]:
        """Median (first token, done) including the queue wait."""
        ttft, tot, _, wait = self.latency(o, state, family, task)
        return ttft + wait, tot + wait


LAT_MIN_N = 10        # a latency cell needs this many answers, else the tier-level cell is used
LAT_SHRINK = 5.0      # pseudo-count pulling a cell's log-spread toward its tier's
LAT_SIG_MIN = 0.15    # floor on the log-spread: a near-constant dev cell must not make the planner certain


def _lat_groups(times: dict[str, list[tuple[float, float]]]) -> dict[str, dict[str, list[tuple[float, float]]]]:
    """Raw times keyed "<tier>|<family>" or "<tier>|<family>|<task>" → per tier, the pooled
    answers of every cell to fit: "<tier>|*", each family and each task."""
    out: dict[str, dict[str, list[tuple[float, float]]]] = {}
    for k, v in times.items():
        parts = k.split("|")
        g = out.setdefault(parts[0], {})
        g.setdefault(f"{parts[0]}|*", []).extend(v)
        g.setdefault(f"{parts[0]}|{parts[1]}", []).extend(v)
        if len(parts) > 2:
            g.setdefault(k, []).extend(v)
    return out


def fit_latency_cells(times: dict[str, list[tuple[float, float]]]) -> dict[str, list[float]]:
    """{"<tier>|<family>[|<task>]": [(ttft_s, total_s), ...]} → {"<tier>|*", "<tier>|<family>"
    and "<tier>|<family>|<task>": [median ttft, median total, log-spread of total, n]}. Cells
    with fewer than LAT_MIN_N answers are dropped (the planner falls back to the coarser cell);
    the tier cell is always kept."""
    import statistics as st
    out: dict[str, list[float]] = {}
    for tk, groups in sorted(_lat_groups(times).items()):
        allv = groups[f"{tk}|*"]
        sig_t = max(LAT_SIG_MIN, st.pstdev([math.log(t) for _, t in allv]))
        out[f"{tk}|*"] = [round(st.median(a for a, _ in allv), 3), round(st.median(t for _, t in allv), 3),
                          round(sig_t, 3), len(allv)]
        for k, v in sorted(groups.items()):
            if k.endswith("|*") or len(v) < LAT_MIN_N:
                continue
            s2 = st.pstdev([math.log(t) for _, t in v]) ** 2
            sig = max(LAT_SIG_MIN, math.sqrt((len(v) * s2 + LAT_SHRINK * sig_t ** 2) / (len(v) + LAT_SHRINK)))
            out[k] = [round(st.median(a for a, _ in v), 3), round(st.median(t for _, t in v), 3), round(sig, 3), len(v)]
    return out


LAT_SAMPLES = 40      # measured (first token, done) pairs kept per latency cell


def fit_latency_samples(times: dict[str, list[tuple[float, float]]], k: int = LAT_SAMPLES) -> dict[str, list[list[float]]]:
    """The measured latency histogram of each cell [M3]): k real (first token, done) pairs
    at evenly spaced ranks of done time, for the same cells fit_latency_cells keeps. The planner
    samples from these; real times are capped by token limits and often multimodal, which a
    lognormal fits badly (dev: P(T2F routing done ≤ 20 s) 0.76 lognormal vs 1.00 measured)."""
    def pick(v: list[tuple[float, float]]) -> list[list[float]]:
        v = sorted(v, key=lambda x: x[1])
        idx = sorted({round(i * (len(v) - 1) / (k - 1)) for i in range(k)}) if len(v) > k else range(len(v))
        return [[round(v[i][0], 3), round(v[i][1], 3)] for i in idx]
    out: dict[str, list[list[float]]] = {}
    for tk, groups in sorted(_lat_groups(times).items()):
        for key, v in sorted(groups.items()):
            if key.endswith("|*") or len(v) >= LAT_MIN_N:
                out[key] = pick(v)
    return out


@dataclass
class PlanScore:
    plan: list[Option]
    cost: float
    quality: float
    p_ttft_ok: float
    p_done_ok: float
    speculative: bool = False
    meets_quality: bool = False
    meets_latency: bool = False
    p_both_ok: float = 0.0           # P(first-token and done targets both met): what the SLA counts

    @property
    def n_cloud(self) -> int:
        return sum(o in CLOUD_OPTIONS for o in self.plan)


@dataclass
class Plan:
    steps: list[Option]                  # model steps (prefix CACHE/T0 handled separately)
    prefix: list[Option]                 # CACHE / T0, always tried first if allowed
    score: PlanScore | None
    skips: list[dict[str, Any]]
    human: bool = False                  # append HUMAN (required, or high stakes below floor)
    speculative: bool = False
    reason: str = ""
    candidates: int = 0


LAMBDA_L = {LatencyClass.INTERACTIVE: 0.002, LatencyClass.NEAR: 0.0005, LatencyClass.BATCH: 0.0}


class Planner:
    def __init__(self, policy: dict[str, Any], est: Estimates | None = None, mc_samples: int = 300,
                 seed: int = 0, mode: str = "enumerate"):
        self.policy = policy
        self.est = est or Estimates()
        self.n = mc_samples
        self.rng = random.Random(seed)
        self.mode = mode           # enumerate | pairwise | cascade_all (ablations)

    # ---------------------------------------------------------------- scoring

    @staticmethod
    def _ctx(labels: Labels, state: SystemState) -> tuple[str, str]:
        return spec(labels.task).family, state.device.profile

    def _J(self, o: Option, labels: Labels, state: SystemState) -> float:
        fam = self._ctx(labels, state)[0]
        t = self.est.te(o, *self._ctx(labels, state))
        _, tot = self.est.latency_mean(o, state, fam, labels.task)
        return t.usd + LAMBDA_L[labels.latency] * tot

    def score(self, plan: list[Option], labels: Labels, state: SystemState, speculative: bool = False) -> PlanScore:
        d = labels.difficulty
        ctx = self._ctx(labels, state)
        reach, cost, q = 1.0, 0.0, 0.0
        n_failed = 0
        for i, o in enumerate(plan):
            t = self.est.te(o, *ctx)
            g = self.est.p(o, d, *ctx) * (self.est.fail_discount ** n_failed)
            last = i == len(plan) - 1
            cost += (1.0 if speculative else reach) * self._J(o, labels, state)
            if last:
                q += reach * (g * t.q_good + (1 - g) * t.q_bad)
            else:
                acc_good, acc_bad = g * (1 - t.beta), (1 - g) * t.alpha
                q += reach * (acc_good * t.q_good + acc_bad * t.q_bad)
                reach *= 1 - acc_good - acc_bad
                n_failed += 1
        p_ttft, p_done, p_both = self._latency_mc(plan, labels, state, speculative)
        bar = min(0.95, self.policy["quality_bar"][labels.stakes.name] + state.bar_boost)
        lat_cfg = self.policy["latency"]
        eps = lat_cfg["epsilon"]
        need_ttft = labels.latency == LatencyClass.INTERACTIVE
        meets_lat = p_done >= 1 - eps and (p_ttft >= 1 - eps if need_ttft else True)
        return PlanScore(plan, cost, q, p_ttft, p_done, speculative, q >= bar, meets_lat, p_both)

    def _latency_mc(self, plan: list[Option], labels: Labels, state: SystemState, speculative: bool) -> tuple[float, float, float]:
        cfg = self.policy["latency"][labels.latency.value]
        L_ttft, L_done = cfg.get("ttft_s", float("inf")), cfg["done_s"]
        d = labels.difficulty
        ctx = self._ctx(labels, state)
        ok_t = ok_d = ok_b = 0
        for _ in range(self.n):
            elapsed = 0.0
            n_failed = 0
            for i, o in enumerate(plan):
                ttft, tot = self.est.sample_latency(o, state, ctx[0], self.rng, labels.task)
                t = self.est.te(o, *ctx)
                g = self.est.p(o, d, *ctx) * (self.est.fail_discount ** n_failed)
                last = i == len(plan) - 1
                good = self.rng.random() < g
                accept = last or (self.rng.random() < ((1 - t.beta) if good else t.alpha))
                start = 0.0 if (speculative and i > 0) else elapsed
                if accept:
                    vis_ttft, done = start + ttft, start + tot
                    if speculative and i > 0:
                        done = max(done, elapsed)
                        vis_ttft = max(vis_ttft, elapsed)
                    ok_t += vis_ttft <= L_ttft
                    ok_d += done <= L_done
                    ok_b += vis_ttft <= L_ttft and done <= L_done
                    break
                elapsed += tot
                n_failed += 1
        return ok_t / self.n, ok_d / self.n, ok_b / self.n

    # ---------------------------------------------------------------- choosing

    def plan(self, allowed: list[Option], labels: Labels, state: SystemState, human_required: bool = False) -> Plan:
        prefix = [o for o in allowed if o in (Option.CACHE, Option.T0)]
        models = [o for o in MODEL_ORDER if o in allowed]
        # T3R and T3 are alternatives for the same tier: never both in one plan.
        cands: list[list[Option]] = []
        for r in range(1, len(models) + 1):
            for combo in itertools.combinations(models, r):
                if Option.T3 in combo and Option.T3R in combo:
                    continue
                cands.append(list(combo))
        if not models:
            return Plan([], prefix, None, [], human=human_required, reason="no_model_option",
                        candidates=0)

        if self.mode == "cascade_all":
            full = [o for o in models if not (o == Option.T3R and Option.T3 in models)]
            cands = [full]
        elif self.mode == "pairwise":
            cands = [self._pairwise(models, labels, state)]

        scores = [self.score(c, labels, state) for c in cands]
        ok = [s for s in scores if s.meets_quality and s.meets_latency]
        reason = "cheapest_feasible"
        spec = False
        if ok:
            best = min(ok, key=lambda s: (round(s.cost, 9), s.n_cloud, len(s.plan)))
        else:
            q_ok = [s for s in scores if s.meets_quality]
            spec_cands = []
            if labels.latency == LatencyClass.INTERACTIVE and self._spec_allowed(state):
                for c in cands:
                    if len(c) == 2:
                        s = self.score(c, labels, state, speculative=True)
                        if s.meets_quality and s.meets_latency:
                            spec_cands.append(s)
            if spec_cands:
                best = min(spec_cands, key=lambda s: (s.cost, s.n_cloud)); spec = True; reason = "speculative"
            elif q_ok:
                singles = [s for s in q_ok if len(s.plan) == 1] or q_ok
                # The SLA needs both targets, so rank by the chance of meeting both.
                best = max(singles, key=lambda s: (s.p_both_ok, s.p_done_ok, -s.cost)); reason = "trim_latency"
            else:
                best = self._below_floor(scores); reason = "below_quality_floor"

        human = human_required or (reason == "below_quality_floor" and labels.stakes == Stakes.HIGH)
        return Plan(best.plan, prefix, best, self._skips(models, best.plan, labels, state), human=human,
                    speculative=spec, reason=reason, candidates=len(cands))

    def _below_floor(self, scores: list[PlanScore]) -> PlanScore:
        """No plan reaches the bar: buy expected quality only at a price the
        institution would pay. Maximise expected Q − cost / usd_per_q, where usd_per_q is the
        value of one unit of expected Q in dollars and cost is the planner's usual J (money plus
        the latency penalty). usd_per_q = inf restores the old rule (highest expected Q at any
        cost); 0 takes the cheapest plan."""
        v = float(self.policy.get("below_floor", {}).get("usd_per_q", math.inf))
        if math.isinf(v):
            return max(scores, key=lambda s: (s.quality, -s.cost))
        if v <= 0:
            return min(scores, key=lambda s: (round(s.cost, 9), -s.quality))
        return max(scores, key=lambda s: (round(s.quality - s.cost / v, 9), -s.cost, -s.n_cloud))

    def _spec_allowed(self, state: SystemState) -> bool:
        return state.budget_usd > state.budget_floor_usd and state.edge_queue < state.edge_admission_limit

    def _pairwise(self, models: list[Option], labels: Labels, state: SystemState) -> list[Option]:
        """Ablation: the pairwise skip-ahead rule alone (p_k > J_k / J_j), perfect verifier."""
        chain = [o for o in models if not (o == Option.T3R and Option.T3 in models)]
        out = []
        for k, j in zip(chain, chain[1:]):
            if self.est.p(k, labels.difficulty, *self._ctx(labels, state)) > self._J(k, labels, state) / max(1e-12, self._J(j, labels, state)):
                out.append(k)
        out.append(chain[-1])
        return out

    def _skips(self, models: list[Option], chosen: list[Option], labels: Labels, state: SystemState) -> list[dict[str, Any]]:
        out = []
        chain = [o for o in models if not (o == Option.T3R and Option.T3 in models)]
        for k, j in zip(chain, chain[1:]):
            out.append({"tier": k.value, "p": round(self.est.p(k, labels.difficulty, *self._ctx(labels, state)), 3),
                        "ratio": round(self._J(k, labels, state) / max(1e-12, self._J(j, labels, state)), 3),
                        "tried": k in chosen})
        return out
