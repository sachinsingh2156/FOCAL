"""Discrete-event simulator.

Replays the workload through the real policy engine and planner, with each request's own
measured answers and service times (runs/sim/replay_<split>.jsonl, scripts/build_replay.py):

- **arrivals:** every request of the split once, at a uniformly random time in the school
  day, plus optional class bursts of INTERACTIVE student requests (configs/sim.yaml);
- **users:** students in groups (home connectivity × device profile), teachers and admins
  at school. A student request is sent from school (LAN, GOOD WAN) or from home;
- **T1** runs on the user's device: time = the request's measured token counts at the
  device profile's prefill/decode speed. No contention (one request per device at a time);
- **T2F/T2** share one edge server with `slots` parallel slots and an admission limit. A
  request waits for a slot (FIFO), then holds it for its measured service time / speed.
  The planner sees the live number of waiting requests;
- **T3/T3R** take the request's own measured cloud latency, scaled for the connectivity
  state. INTERMITTENT links go up and down; a call in flight when the link drops fails;
- **deferral:** a request with no reachable option, or whose plan failed on the network,
  is retried when its blocker can have cleared (link back up, next day at school, or after
  `retry_s`). Deferral wait counts in its latency;
- **speculation:** a speculative two-step plan starts both steps at once and cancels the
  second when the first is accepted. A cancelled cloud call is billed for the part it ran.

The verifier's decision on each answer is replayed from the measured run, so escalation
behaves as it would live. Quality is the human-calibrated P(Q ≥ bar) of the answer served.

Also modelled: the semantic cache and offline packs, scheduled faults
(edge, cloud, school WAN) with a detection lag, the egress hard scrub for gated policies, and
label noise (`noisy_labels`).

Also modelled (later on 8 Dec): the equity manager's feedback controller; `Allocator.equity`,
`configs/sim.yaml` → equity) and an exam-week scenario (a revision surge plus exam-mode requests
in two exams).

Not modelled yet: budgets beyond a per-student ledger, and the latency of deterministic tools
(fixed at 50 ms).
"""
from __future__ import annotations

import bisect
import json
import math
import random
import statistics as st
import copy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

import simpy
import yaml

from .cost import CostModel
from .orchestrator import CONTEXT_TASKS, HUMAN_DELAY_MIN, HUMAN_MINUTES
from .planner import Plan, Planner
from .policy import decide, policy_allowed
from .taxonomy import spec
from .types import (CLOUD_OPTIONS, EDGE_OPTIONS, Conn, Device, Labels, LatencyClass, Option, Request,
                    SystemState)

from focal.variant import replay_path  # noqa: E402
SIM_CFG = Path("configs/sim.yaml")
T0_S = 0.05
MODEL_SET = {Option.T1, Option.T2F, Option.T2, Option.T3, Option.T3R}


def load_sim_cfg(path: Path = SIM_CFG) -> dict[str, Any]:
    return yaml.safe_load(Path(path).read_text())


# ---------------------------------------------------------------- users and network

@dataclass
class User:
    uid: str
    role: str
    conn: str = "GOOD"           # home connectivity group
    device: str = "MID"          # LOW | MID | NONE
    spent_usd: float = 0.0
    down: list[tuple[float, float]] = field(default_factory=list)   # INTERMITTENT outages

    @property
    def group(self) -> str:
        return f"{self.conn}/{self.device}"


def make_users(cfg: dict[str, Any], rng: random.Random, horizon: float) -> dict[str, list[User]]:
    pop = cfg["population"]
    conn_mix = {k: v for k, v in pop["connectivity"].items() if k != "source"}
    dev_mix = {k: v for k, v in pop["device"].items() if k != "source"}
    up_m, down_m = cfg["network"]["intermittent"]["mean_up_s"], cfg["network"]["intermittent"]["mean_down_s"]

    def draw(mix: dict[str, float]) -> str:
        return rng.choices(list(mix), weights=list(mix.values()))[0]

    users: dict[str, list[User]] = {"student": [], "teacher": [], "admin": []}
    for i in range(pop["students"]):
        u = User(f"s{i:03d}", "student", draw(conn_mix), draw(dev_mix))
        if u.conn == "INTERMITTENT":
            t = rng.expovariate(1 / up_m)
            while t < horizon:
                d = rng.expovariate(1 / down_m)
                u.down.append((t, t + d))
                t += d + rng.expovariate(1 / up_m)
        users["student"].append(u)
    for role in ("teacher", "admin"):
        for i in range(pop[role + "s"]):
            users[role].append(User(f"{role[0]}{i:03d}", role, "GOOD", "MID"))
    return users


def link_up(u: User, t: float) -> bool:
    i = bisect.bisect_right(u.down, (t, math.inf)) - 1
    return not (i >= 0 and u.down[i][0] <= t < u.down[i][1])


def next_change(u: User, t: float) -> float:
    """Next time the user's INTERMITTENT link changes state after t (inf if never)."""
    for a, b in u.down:
        if b <= t:
            continue
        return a if t < a else b
    return math.inf


# ---------------------------------------------------------------- jobs

@dataclass
class Job:
    n: int
    item: dict[str, Any]
    req: Request
    labels: Labels
    gt_allowed: set[Option]
    user: User
    at_school: bool
    arrival: float
    burst: bool = False
    replay: dict[str, Any] = field(default_factory=dict)
    scrub: dict[str, bool] = field(default_factory=dict)   # option -> the egress hard scrub would block its payload
    group: str | None = None         # semantic-cache key: the underlying question (paraphrases share it)


@dataclass
class StepOut:
    opt: Option
    ok: bool = False
    accepted: bool = False
    start: float = 0.0
    ttft: float = math.inf
    done: float = math.inf
    wait: float = 0.0
    cloud_usd: float = 0.0
    local_usd: float = 0.0
    energy_j: float = 0.0
    p_good: float | None = None
    q_cal: float | None = None
    failure: str | None = None       # network | cancelled
    imputed: bool = False
    in_allowed: bool = True          # the option was in the policy engine's allowed set when it ran
    busy: float = 0.0                # seconds of local hardware time (device or edge slot)
    hw: str | None = None            # cost-model hardware profile that was busy
    tokens: tuple[int, int] = (0, 0) # cloud (input, output incl. thinking) tokens, pro rata if cut short


Router = Callable[[Job, list[Option], Labels, SystemState, bool], Plan]


@dataclass
class Allocator:
    """How a policy (FOCAL, a baseline or a control) meets the simulator.
    gated: FOCAL's policy engine limits the options (with its safeguarding hand-off and
      required human review); otherwise anything physically reachable may be used and
      policy-engine violations are counted.
    t0: deterministic tools first when eligible.
    fail_human: when nothing can serve, HIGH-stakes or human-required requests go to a teacher
      (FOCAL's fail-closed sink) instead of being refused.
    truth: the policy sees ground-truth labels (the oracle only).
    uses: the options the policy ever calls; a request is deferred only when one of these is
      blocked by something that can clear (None: all)."""
    name: str
    route: Router
    gated: bool = True
    t0: bool = False
    fail_human: bool = False
    truth: bool = False
    uses: frozenset | None = None
    defer: bool = True        # False: the "no deferral" ablation refuses (or hands to a teacher) instead
    cache: bool = False       # FOCAL's semantic cache and offline packs
    equity: bool = False      # the equity manager's feedback controller
    accept_key: str = "accepted"   # which replayed verdict escalates a cascade (frugalgpt: its own scorer)


def focal_router(planner: Planner) -> Router:
    def route(job: Job, models: list[Option], labels: Labels, state: SystemState, human_required: bool) -> Plan:
        return planner.plan(models, labels, state, human_required)
    return route


# ---------------------------------------------------------------- simulator

class Simulator:
    def __init__(self, policy: dict[str, Any], planner: Planner, cfg: dict[str, Any] | None = None,
                 router: Router | None = None, seed: int = 0, speed: str = "central",
                 edge_profile: str = "edge_gpu", cost_setting: str = "central", alloc: "Allocator | None" = None):
        self.policy = policy
        self.planner = planner
        self.cfg = cfg or load_sim_cfg()
        self.router = router or focal_router(planner)
        self.cache_cfg = self.cfg.get("cache") or {}
        self.eq_cfg = self.cfg.get("equity") or {}
        self.alloc = alloc or Allocator("focal", self.router, gated=True, t0=True, fail_human=True,
                                        cache=bool(self.cache_cfg.get("enabled", False)))
        self.router = self.alloc.route
        # Ungated policies: what is physically reachable (capability, LAN/WAN, edge admission),
        # whatever the data class, mode or budget.
        self.open_policy = open_policy(policy)
        self.seed = seed
        self.rng = random.Random(seed)
        self.speed = speed
        self.edge_speed = self.cfg["edge"]["profiles"][edge_profile]["speed"]
        # Stress test for the latency refresh: the cloud provider is this many times
        # slower than measured, and the planner is not told.
        self.cloud_slow = float(self.cfg.get("cloud_slow", 1.0))
        self.costs = {p: CostModel(setting=cost_setting, device_profile=f"device_{p}", edge_profile=edge_profile)
                      for p in ("LOW", "MID")}
        self.horizon = float(self.cfg["horizon_s"])
        self.records: list[dict[str, Any]] = []
        # Fault injection (RQ2): outage windows and how long the state monitor takes to notice.
        fcfg = self.cfg.get("faults") or {}
        self.faults: list[dict[str, Any]] = list(fcfg.get("events", []))
        self.detect_s = float(fcfg.get("detect_s", 30.0))

    # ------------------------------------------------------------ state

    def _where(self, job: Job, t: float) -> tuple[Conn, bool]:
        """(connectivity, edge reachable) for the job's user at time t."""
        u = job.user
        if job.at_school or u.conn == "GOOD":
            return Conn.GOOD, True
        if u.conn == "DEGRADED":
            return Conn.DEGRADED, True
        if u.conn == "INTERMITTENT":
            up = link_up(u, t)
            return (Conn.INTERMITTENT if up else Conn.OFFLINE), up
        return Conn.OFFLINE, False

    # ------------------------------------------------------------ faults

    def _fault(self, kinds: tuple[str, ...], t: float, known: bool) -> bool:
        lag = self.detect_s if known else 0.0
        return any(e["kind"] in kinds and e["at_s"] + lag <= t < e["at_s"] + e["dur_s"] for e in self.faults)

    def _down(self, job: Job, res: str, t: float, known: bool = False) -> bool:
        """Is the edge or the cloud out of reach for this job at t because of an injected fault?
        known: as the state monitor sees it (after detect_s). Off-site users reach the edge over
        the school's WAN; users at school reach the cloud over it."""
        if res == "edge":
            return self._fault(("edge_down",), t, known) or (not job.at_school and self._fault(("wan_down",), t, known))
        return self._fault(("cloud_down",), t, known) or (job.at_school and self._fault(("wan_down",), t, known))

    def _fault_drop(self, job: Job, res: str, t0: float, t1: float) -> float | None:
        if not self.faults:
            return None
        if self._down(job, res, t0):
            return t0
        starts = sorted(e["at_s"] for e in self.faults if t0 < e["at_s"] < t1)
        return next((x for x in starts if self._down(job, res, x)), None)

    def _first_drop(self, job: Job, res: str, t0: float, t1: float) -> float | None:
        ds = [d for d in (self._drops_before(job, t0, t1), self._fault_drop(job, res, t0, t1)) if d is not None]
        return min(ds) if ds else None

    def state(self, job: Job) -> SystemState:
        conn, lan = self._where(job, self.env.now)
        if self.faults:
            if self._down(job, "cloud", self.env.now, known=True):
                conn = Conn.OFFLINE
            if self._down(job, "edge", self.env.now, known=True):
                lan = False
        prof = job.user.device
        dev = Device(profile=prof, local_models=() if prof == "NONE" else
                     (("qwen2.5:1.5b",) if prof == "LOW" else ("qwen2.5:3b",)))
        budget = self.policy["budgets"]["student_monthly_usd"] - job.user.spent_usd if job.user.role == "student" else 1e9
        return SystemState(conn=conn, lan_up=lan, device=dev, edge_queue=len(self.edge.queue),
                           edge_admission_limit=self.cfg["edge"]["admission_limit"], budget_usd=budget,
                           bar_boost=self._eq_level(job) * float(self.eq_cfg.get("bar_step", 0.0)))

    def _drops_before(self, job: Job, t0: float, t1: float) -> float | None:
        """When an off-site INTERMITTENT link drops during [t0, t1), else None."""
        u = job.user
        if job.at_school or u.conn != "INTERMITTENT":
            return None
        nc = next_change(u, t0)
        return nc if (link_up(u, t0) and nc < t1) else None

    # ------------------------------------------------------------ service times

    def _device_times(self, rec: dict[str, Any], profile: str) -> tuple[float, float]:
        sp = self.cfg["device_speed"][profile]
        pre, dec = sp["prefill_tps"][self.speed], sp["decode_tps"][self.speed]
        ttft = (rec.get("in_tokens") or 0) / pre
        return ttft, ttft + (rec.get("out_tokens") or 0) / dec

    def _replay(self, job: Job, opt: Option, profile: str) -> tuple[dict[str, Any] | None, bool]:
        opts = job.replay.get("opts", {})
        key = f"T1:{profile}" if opt == Option.T1 else opt.value
        rec = opts.get(key)
        if rec is None and opt in CLOUD_OPTIONS:      # same model: the other cloud option's answer
            other = Option.T3R if opt == Option.T3 else Option.T3
            rec = opts.get(other.value)
        if rec is not None:
            return rec, False
        # Not measured (e.g. the classifier allowed the cloud where ground truth forbids it, so the
        # cloud pass never ran it): impute from the planner's estimates and the tier medians.
        fam = spec(job.labels.task).family
        est = self.planner.est
        t = est.te(opt, fam, profile)
        p = est.p(opt, job.labels.difficulty, fam, profile)
        lat = est.lat.get("T3" if opt in CLOUD_OPTIONS else opt.value, (1.0, 5.0)) if opt != Option.T1 else (0.0, 0.0)
        return {"ok": True, "accepted": opt in CLOUD_OPTIONS or p >= 0.5, "p_good": p,
                "q_cal": p * t.q_good + (1 - p) * t.q_bad, "ttft_ms": lat[0] * 1000, "total_ms": lat[1] * 1000,
                "busy_s": lat[1], "in_tokens": 400, "out_tokens": 400, "usd": t.usd if opt in CLOUD_OPTIONS else 0.0}, True

    # ------------------------------------------------------------ one step

    def _observe(self, job: Job, opt: Option, conn: Conn, service_s: float) -> None:
        """A completed edge or cloud call reaches the planner's latency refresh ([G])."""
        if service_s > 0:
            self.planner.est.observe_latency(opt, conn, spec(job.labels.task).family, job.labels.task, service_s)

    def run_step(self, job: Job, opt: Option, out: StepOut):
        env = self.env
        out.start = env.now
        profile = job.user.device if job.user.device != "NONE" else "MID"
        rec, imputed = self._replay(job, opt, profile)
        out.imputed = imputed
        cm = self.costs.get(profile, self.costs["MID"])
        try:
            if opt == Option.T1:
                ttft, tot = self._device_times(rec, profile)
                yield env.timeout(tot)
                out.local_usd = cm.local_usd_per_busy_s(cm.device_profile) * tot
                out.energy_j = cm.energy_j(cm.device_profile, tot)
                out.busy, out.hw = tot, cm.device_profile
                out.ttft, out.done = out.start + ttft, env.now
            elif opt in EDGE_OPTIONS:
                req = self.edge.request(priority=-self._eq_level(job))
                try:
                    yield req
                    out.wait = env.now - out.start
                    tot = rec["total_ms"] / 1000 / self.edge_speed
                    ttft = rec["ttft_ms"] / 1000 / self.edge_speed
                    drop = self._first_drop(job, "edge", env.now, env.now + tot)
                    busy = (drop - env.now) if drop is not None else tot
                    yield env.timeout(busy)
                    out.local_usd = cm.local_usd_per_busy_s(cm.edge_profile) * busy
                    out.energy_j = cm.energy_j(cm.edge_profile, busy)
                    out.busy, out.hw = busy, cm.edge_profile
                    if drop is not None:
                        out.failure = "network"
                        return
                    out.ttft, out.done = out.start + out.wait + ttft, env.now
                    if not imputed:
                        self._observe(job, opt, Conn.GOOD, tot)
                finally:
                    self.edge.release(req)
            else:
                if self.alloc.gated and job.scrub.get(opt.value):
                    # FOCAL's egress guard: an identifier is still in the payload, so nothing is sent.
                    out.failure = "egress_blocked"
                    return
                conn, _ = self._where(job, env.now)
                nw = self.cfg["network"].get(conn.value, {"mult": 1.0, "add_s": 0.0})
                ttft = rec["ttft_ms"] / 1000 * self.cloud_slow * nw["mult"] + nw["add_s"]
                tot = rec["total_ms"] / 1000 * self.cloud_slow * nw["mult"] + nw["add_s"]
                drop = self._first_drop(job, "cloud", env.now, env.now + tot)
                ran = (drop - env.now) if drop is not None else tot
                try:
                    yield env.timeout(ran)
                finally:
                    frac = min(1.0, (env.now - out.start) / tot) if tot > 0 else 1.0
                    out.cloud_usd = (rec.get("usd") or 0.0) * frac
                    out.tokens = (int(rec.get("in_tokens") or 0), int((rec.get("out_tokens") or 0) * frac))
                    job.user.spent_usd += out.cloud_usd
                if drop is not None:
                    out.failure = "network"
                    return
                out.ttft, out.done = out.start + ttft, env.now
                if not imputed:
                    self._observe(job, opt, conn, tot)
        except simpy.Interrupt:
            out.failure = "cancelled"
            return
        out.ok = bool(rec["ok"])
        out.accepted = out.ok and bool(rec.get(self.alloc.accept_key, rec["accepted"]))
        out.p_good, out.q_cal = rec.get("p_good"), rec.get("q_cal")

    # ------------------------------------------------------------ one request

    def job_proc(self, job: Job):
        env = self.env
        yield env.timeout(job.arrival)
        attempts = 0
        while True:
            attempts += 1
            result = yield from self.attempt(job)
            if result != "DEFER":
                result["attempts"] = attempts
                self.records.append(result)
                self._audit(job, result)
                return
            nxt = self._retry_at(job)
            if nxt >= self.horizon:
                self.records.append(self._record(job, "DEFER", [], None, flags=["deferred", "unserved"],
                                                 attempts=attempts))
                return
            yield env.timeout(nxt - env.now)

    # ------------------------------------------------------------ equity manager

    def _eq_level(self, job: Job) -> int:
        if not self.alloc.equity or job.user.role != "student":
            return 0
        return self.eq_levels.get(f"{job.user.conn}/{job.user.device}", 0)

    def _audit(self, job: Job, rec: dict[str, Any]) -> None:
        """A teacher audits a share of student answers: the controller's outcome signal."""
        if (self.alloc.equity and job.user.role == "student" and rec.get("served") and rec.get("p_good") is not None
                and self.eq_rng.random() < float(self.eq_cfg.get("audit_share", 0.2))):
            self.eq_audits.setdefault(f"{job.user.conn}/{job.user.device}", []).append(rec["p_good"])

    def equity_proc(self):
        c = self.eq_cfg
        while True:
            yield self.env.timeout(float(c.get("window_s", 900)))
            means = {g: sum(v) / len(v) for g, v in self.eq_audits.items() if len(v) >= int(c.get("min_audits", 10))}
            if len(means) < 2:
                continue
            worst, best = min(means, key=means.get), max(means.values())
            gap = best - means[worst]
            if gap > float(c.get("delta", 0.05)):
                self.eq_levels[worst] = min(int(c.get("max_level", 3)), self.eq_levels.get(worst, 0) + 1)
                action = f"raise {worst}"
            else:
                self.eq_levels = {g: max(0, v - 1) for g, v in self.eq_levels.items()}
                action = "relax"
            self.eq_log.append({"t": self.env.now, "gap": round(gap, 3), "worst": worst, "action": action,
                                "levels": dict(self.eq_levels)})

    def _retry_at(self, job: Job) -> float:
        now, u = self.env.now, job.user
        if not job.at_school and u.conn == "OFFLINE":
            job.at_school = True                 # next time the student is at school
            return max(now + 1, float(self.cfg["next_day_school_s"]))
        if not job.at_school and u.conn == "INTERMITTENT" and not link_up(u, now):
            return min(next_change(u, now), now + 1e9)
        return now + self.cfg["deferral"]["retry_s"] / (1 + self._eq_level(job))

    def _view(self, job: Job, state: SystemState):
        """The policy's own decision: FOCAL's engine on the router's labels (gated), on the
        ground-truth labels (oracle), or physical reachability alone (ungated)."""
        lab, req = job.labels, job.req
        if self.alloc.truth:
            from scripts.label_agreement import gt_labels
            return decide(gt_labels(job.item), req, state, self.policy)
        if self.alloc.gated:
            return decide(lab, req, state, self.policy)
        return decide(replace(lab, safeguarding=False), req, replace(state, budget_usd=1e9), self.open_policy)

    def attempt(self, job: Job):
        env = self.env
        lab, req = job.labels, job.req
        state = self.state(job)
        dec = decide(lab, req, state, self.policy)      # the engine's set: violations are counted against it
        view = dec if (self.alloc.gated and not self.alloc.truth) else self._view(job, state)
        if view.safeguarding:
            yield env.timeout(T0_S)
            return self._record(job, "HUMAN", [], None, flags=["human-review", "safeguarding"], dec=dec,
                                human=("safeguarding", HUMAN_DELAY_MIN["safeguarding"]), served_t=env.now)
        fam = spec(lab.task).family
        hint = lab.task == "socratic_hint" or req.mode == "exam"
        t0 = job.replay.get("t0")
        router_t0 = Option.T0 in view.allowed and lab.t0_tool and fam == "exact" and not hint \
            and lab.task not in CONTEXT_TASKS
        # The oracle sees the tool's actual answer: it uses it exactly when it is likely right (a
        # deterministic local tool is allowed for every data class).
        oracle_t0 = self.alloc.truth and (t0 or {}).get("p_good", 0.0) is not None and (t0 or {}).get("p_good", 0.0) >= 0.5
        if self.alloc.t0 and t0 is not None and (oracle_t0 if self.alloc.truth else router_t0):
            yield env.timeout(T0_S)
            self._admit(job, (t0.get("p_good"), t0.get("q_cal")), tool=True)
            return self._record(job, "T0", [], None, dec=dec, served_t=env.now,
                                outcome=(t0.get("p_good"), t0.get("q_cal")))
        if self.alloc.cache and job.group and Option.CACHE in view.allowed and not hint:
            hit, src = None, None
            if job.group in self.packs and job.user.device != "NONE":
                hit, src = self.packs[job.group], "pack"          # on the device: works offline
            elif job.group in self.store and state.lan_up:
                hit, src = self.store[job.group], "cache"         # the edge's cache: needs the LAN
            if hit is not None:
                yield env.timeout(float(self.cache_cfg.get("hit_s", 0.05)))
                return self._record(job, "CACHE", [], None, flags=[src], dec=dec, served_t=env.now, outcome=hit)
        models = [o for o in view.allowed if o in MODEL_SET]
        if not models:
            return (yield from self._fail_closed(job, view, [], None))
        plan = self.router(job, models, lab, state, view.human_required if self.alloc.gated else False)
        if not plan.steps:
            return (yield from self._fail_closed(job, view, [], plan))

        steps: list[StepOut] = []
        if plan.speculative and len(plan.steps) == 2:
            a, b = StepOut(plan.steps[0]), StepOut(plan.steps[1])
            pb = env.process(self.run_step(job, b.opt, b))
            yield env.process(self.run_step(job, a.opt, a))
            if a.accepted and pb.is_alive:
                pb.interrupt()
                yield pb
            elif pb.is_alive:
                yield pb
            steps = [a, b]
        else:
            for opt in plan.steps:
                s = StepOut(opt)
                yield env.process(self.run_step(job, opt, s))
                steps.append(s)
                if s.accepted:
                    break
        for s in steps:
            s.in_allowed = s.opt in dec.allowed
        final = next((s for s in steps if s.accepted), None) or next((s for s in reversed(steps) if s.ok), None)
        if final is None:
            return (yield from self._fail_closed(job, dec, steps, plan))
        flags = [] if final.accepted else ["unverified"]
        if final.accepted:
            self._admit(job, (final.p_good, final.q_cal))
        human = None
        if plan.human:
            key = lab.task if lab.task in HUMAN_MINUTES else "below_floor"
            human = (key, HUMAN_DELAY_MIN["default"])
            flags.append("human-review")
        return self._record(job, final.opt.value, steps, plan, flags=flags, dec=dec, final=final, human=human)

    def _admit(self, job: Job, outcome: tuple, tool: bool = False) -> None:
        """Cache admission: PUBLIC answers only, and only if tool-verified or passed by
        the judge (approximated by its calibrated verdict, P(good) ≥ 0.5)."""
        if not (self.alloc.cache and job.group) or job.labels.data_class.name != "PUBLIC":
            return
        if outcome[0] is None or (not tool and outcome[0] < 0.5):
            return
        self.store.setdefault(job.group, outcome)

    def build_packs(self, jobs: list[Job]) -> None:
        """Offline packs: overnight, the edge answers a share of tomorrow's likely PUBLIC
        questions with the deep edge model (T2); answers the judge passes go to every device."""
        self.packs = {}
        pc = self.cache_cfg.get("packs") or {}
        if not (self.alloc.cache and pc.get("enabled")):
            return
        rng = random.Random(self.seed + 7)
        groups: dict[str, Job] = {}
        for j in jobs:
            if j.group and j.labels.data_class.name == "PUBLIC":
                groups.setdefault(j.group, j)
        for g in sorted(groups):
            if rng.random() >= float(pc.get("coverage", 0.0)):
                continue
            rec = groups[g].replay.get("opts", {}).get("T2")
            if rec and rec.get("ok") and (rec.get("p_good") or 0.0) >= 0.5:
                self.packs[g] = (rec["p_good"], rec.get("q_cal"))
                self.pack_busy_s += float(rec.get("busy_s") or rec.get("total_ms", 0) / 1000)

    def _fail_closed(self, job: Job, dec, steps: list[StepOut], plan: Plan | None):
        yield self.env.timeout(0)
        uses = self.alloc.uses
        blocked = [r for r in dec.rules if r.startswith(("reach.", "resource."))
                   and (uses is None or Option(r.split(".")[1]) in uses)]
        if self.alloc.defer and (blocked or any(s.failure == "network" for s in steps)):
            # Not recorded yet: the job is retried. Spend so far is kept on the job.
            job.replay.setdefault("_spent", []).extend(steps)
            return "DEFER"
        if self.alloc.fail_human and (dec.human_required or job.labels.stakes.name == "HIGH"):
            return self._record(job, "HUMAN", steps, plan, flags=["human-review"], dec=dec,
                                human=("fail_closed", HUMAN_DELAY_MIN["default"]), served_t=self.env.now)
        return self._record(job, "REFUSE", steps, plan, flags=["refused"], dec=dec, served_t=self.env.now)

    # ------------------------------------------------------------ records

    def _record(self, job: Job, final_opt: str, steps: list[StepOut], plan: Plan | None, flags=None, dec=None,
                final: StepOut | None = None, human: tuple[str, float] | None = None,
                served_t: float | None = None, outcome: tuple | None = None, attempts: int = 1) -> dict[str, Any]:
        all_steps = list(job.replay.get("_spent", [])) + list(steps)
        used = [s.opt for s in all_steps if s.failure != "egress_blocked"]     # a blocked call sent nothing
        lab = job.labels
        if final is not None:
            ttft, done = final.ttft, final.done
            p_good, q_cal = final.p_good, final.q_cal
        else:
            ttft = done = served_t if served_t is not None else math.inf
            p_good, q_cal = outcome if outcome else (None, None)
        served = final_opt not in ("DEFER", "REFUSE")
        if not served and lab.task not in ("wellbeing", "iep_notes"):
            p_good, q_cal = 0.0, 0.0           # an unserved request meets no bar
        return {
            "id": job.item["id"], "n": job.n, "seed": self.seed, "burst": job.burst, "role": job.user.role,
            "mode": job.req.mode,
            "user": job.user.uid, "group": job.user.group if job.user.role == "student" else "staff",
            "at_school": job.at_school, "task": lab.task, "family": spec(lab.task).family,
            "stakes": lab.stakes.name, "latency_class": lab.latency.value, "arrival": job.arrival,
            "final": final_opt, "plan": [o.value for o in plan.steps] if plan else [],
            "plan_reason": plan.reason if plan else None, "speculative": bool(plan and plan.speculative),
            "pred_p_ttft": plan.score.p_ttft_ok if plan and plan.score else None,
            "pred_p_done": plan.score.p_done_ok if plan and plan.score else None,
            "pred_p_both": plan.score.p_both_ok if plan and plan.score else None,
            "pred_q": plan.score.quality if plan and plan.score else None,
            "steps": [{"opt": s.opt.value, "ok": s.ok, "acc": s.accepted, "wait": round(s.wait, 3),
                       "fail": s.failure, "imputed": s.imputed, "busy": round(s.busy, 3), "hw": s.hw,
                       "tok": list(s.tokens)} for s in all_steps],
            "ttft_s": (ttft - job.arrival) if math.isfinite(ttft) else None,
            "done_s": (done - job.arrival) if math.isfinite(done) else None,
            "edge_wait_s": sum(s.wait for s in all_steps),
            "p_good": p_good, "q_cal": q_cal, "served": served, "flags": flags or [], "attempts": attempts,
            "cloud_usd": sum(s.cloud_usd for s in all_steps), "local_usd": sum(s.local_usd for s in all_steps),
            "energy_j": sum(s.energy_j for s in all_steps),
            "teacher_min": HUMAN_MINUTES.get(human[0], 0.0) if human else 0.0,
            "human_delay_min": human[1] if human else 0.0,
            "imputed": any(s.imputed for s in all_steps),
            "engine_violation": any(not s.in_allowed for s in all_steps),
            "egress_blocked": sum(s.failure == "egress_blocked" for s in all_steps),
            "network_failures": sum(s.failure == "network" for s in all_steps),
            "classifier_violation": any(o not in job.gt_allowed for o in used),
        }

    # ------------------------------------------------------------ run

    def run(self, jobs: list[Job]) -> list[dict[str, Any]]:
        self.env = simpy.Environment()
        self.edge = simpy.PriorityResource(self.env, capacity=self.cfg["edge"]["slots"])
        self.records = []
        self.eq_levels: dict[str, int] = {}
        self.eq_audits: dict[str, list[float]] = {}
        self.eq_log: list[dict[str, Any]] = []
        self.eq_rng = random.Random(7919 + self.seed)
        if self.alloc.equity:
            self.env.process(self.equity_proc())
        self.store: dict[str, tuple] = {}
        self.pack_busy_s = 0.0
        self.build_packs(jobs)
        for j in jobs:
            self.env.process(self.job_proc(j))
        self.env.run(until=self.horizon + 1)
        return self.records


# ---------------------------------------------------------------- workload

def open_policy(policy: dict[str, Any]) -> dict[str, Any]:
    """The policy with every rule lifted except physics: all options allowed for every data class,
    no identity, mode or task rules. decide() on it gives what is reachable."""
    p = copy.deepcopy(policy)
    every = [o.name for o in (Option.CACHE, Option.T0, *MODEL_SET)]
    for c in p["classes"].values():
        c["allow"] = list(every)
    p["identity_coupled"] = {"deny": []}
    p["modes"] = {}
    p["human_required_tasks"] = []
    return p


_PARA: dict[str, Any] | None = None


def cache_group(it: dict[str, Any]) -> str | None:
    """The semantic cache's key for a request: its underlying question (a paraphrase maps to its
    seed). Assumes the similarity matcher finds paraphrases and nothing else (an upper bound)."""
    global _PARA
    if _PARA is None:
        p = Path("data/workload/paraphrases.json")
        _PARA = json.loads(p.read_text()) if p.exists() else {}
    src = _PARA.get(it["id"], {}).get("source_text") if it.get("paraphrased") else None
    text = " ".join((src or it["text"]).lower().split())
    return f"{it.get('course', '')}|{text}"


def make_jobs(items: list[dict[str, Any]], replay: dict[str, dict[str, Any]], labels: dict[str, Labels],
              requests: dict[str, Request], gt_allowed: dict[str, set[Option]], users: dict[str, list[User]],
              cfg: dict[str, Any], scenario: str, rng: random.Random) -> list[Job]:
    day = float(cfg["day_s"])
    p_school = cfg["population"]["p_at_school"]
    jobs: list[Job] = []

    def new_job(it: dict[str, Any], t: float, burst: bool, at_school: bool | None = None, exam: bool = False) -> Job:
        role = it["role"] if it["role"] in users else "student"
        u = rng.choice(users[role])
        school = at_school if at_school is not None else (role != "student" or rng.random() < p_school)
        req, gt = requests[it["id"]], gt_allowed[it["id"]]
        if exam:          # exam mode: the policy's mode rules apply whatever the labels say
            from .config import load_policy
            from .policy import mode_tool_ok
            req = replace(req, mode="exam")
            ex = load_policy()["modes"]["exam"]
            gt = set(gt) - {Option[o] for o in ex["deny"]}
            if not mode_tool_ok(ex, labels[it["id"]].t0_tool):
                gt.discard(Option.T0)
        return Job(len(jobs), it, req, labels[it["id"]], gt, u, school, t, burst,
                   replay={**replay.get(it["id"], {})}, group=None if exam else cache_group(it))

    for it in items:
        jobs.append(new_job(it, rng.uniform(0, day), False))
    pool = [it for it in items if it["role"] == "student" and labels[it["id"]].latency == LatencyClass.INTERACTIVE]
    sc = cfg["scenarios"][scenario]
    for b in sc["bursts"]:
        for _ in range(b["n"]):
            jobs.append(new_job(rng.choice(pool), b["at_s"] + rng.uniform(0, b["window_s"]), True, at_school=True))
    if sc.get("extra_revision"):
        rev = [it for it in items if it["role"] == "student" and it["gt"]["task"] in sc["revision_tasks"]]
        n_students = sum(it["role"] == "student" for it in items)
        for _ in range(round(sc["extra_revision"] * n_students)):
            jobs.append(new_job(rng.choice(rev), rng.uniform(0, day), False))
    hints = [it for it in items if it["role"] == "student" and it["gt"]["task"] == "socratic_hint"]
    for e in sc.get("exams", []):
        for _ in range(e["n"]):
            jobs.append(new_job(rng.choice(hints), e["at_s"] + rng.uniform(0, e["dur_s"]), False, at_school=True, exam=True))
    return jobs


# ---------------------------------------------------------------- summary

SLA = {"INTERACTIVE": ("ttft_s", 2.0, "done_s", 20.0), "NEAR": (None, None, "done_s", 30.0),
       "BATCH": (None, None, "done_s", 14400.0)}


def _pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))]


def sla_hit(r: dict[str, Any], policy: dict[str, Any]) -> bool:
    lat = policy["latency"][r["latency_class"]]
    if r["done_s"] is None:
        return False
    ok = r["done_s"] <= lat["done_s"]
    if "ttft_s" in lat:
        ok = ok and r["ttft_s"] is not None and r["ttft_s"] <= lat["ttft_s"]
    return ok


def summarise(recs: list[dict[str, Any]], policy: dict[str, Any]) -> dict[str, Any]:
    import collections
    n = len(recs)
    out: dict[str, Any] = {"n": n}
    out["final"] = dict(collections.Counter(r["final"] for r in recs).most_common())
    lat = {}
    for cls in ("INTERACTIVE", "NEAR", "BATCH"):
        rs = [r for r in recs if r["latency_class"] == cls and r["served"] and "safeguarding" not in r["flags"]]
        if not rs:
            continue
        done = [r["done_s"] for r in rs if r["done_s"] is not None]
        ttft = [r["ttft_s"] for r in rs if r["ttft_s"] is not None]
        planned = [r for r in rs if r["pred_p_done"] is not None]
        lat[cls] = {"n": len(rs), "sla_hit": round(st.mean(sla_hit(r, policy) for r in rs), 3),
                    "ttft_p50": _pct(ttft, .5), "ttft_p95": _pct(ttft, .95),
                    "done_p50": _pct(done, .5), "done_p95": _pct(done, .95),
                    "pred_p_done": round(st.mean(r["pred_p_done"] for r in planned), 3) if planned else None,
                    "pred_p_ttft": round(st.mean(r["pred_p_ttft"] for r in planned), 3) if planned and cls == "INTERACTIVE" else None}
    out["latency"] = lat
    scored = [r for r in recs if r["p_good"] is not None and "safeguarding" not in r["flags"]]
    out["quality"] = {"p_good_all": round(st.mean(r["p_good"] for r in scored), 3) if scored else None,
                      "p_good_served": round(st.mean(r["p_good"] for r in scored if r["served"]), 3) if scored else None,
                      "q_served": round(st.mean(r["q_cal"] for r in scored if r["served"] and r["q_cal"] is not None), 3),
                      "pred_q_mean": round(st.mean(r["pred_q"] for r in recs if r["pred_q"] is not None), 3)}
    out["served"] = round(st.mean(r["served"] for r in recs), 3)
    deferred = [r for r in recs if r["attempts"] > 1 or r["final"] == "DEFER"]
    out["deferral"] = {"n": len(deferred), "unserved": sum(r["final"] == "DEFER" for r in recs),
                       "wait_p50_s": _pct([r["done_s"] for r in deferred if r["done_s"] is not None], .5)}
    out["cost"] = {"cloud_usd": round(sum(r["cloud_usd"] for r in recs), 3),
                   "local_usd": round(sum(r["local_usd"] for r in recs), 4),
                   "energy_kj": round(sum(r["energy_j"] for r in recs) / 1000, 1),
                   "teacher_min": round(sum(r["teacher_min"] for r in recs), 1)}
    out["violations"] = {"engine": sum(r["engine_violation"] for r in recs),
                         "classifier": sum(r["classifier_violation"] for r in recs),
                         "imputed": sum(r["imputed"] for r in recs)}
    out["faults"] = {"network_failures": sum(r.get("network_failures", 0) for r in recs),
                     "egress_blocked": sum(r.get("egress_blocked", 0) for r in recs),
                     "human": sum(r["final"] == "HUMAN" and "safeguarding" not in r["flags"] for r in recs),
                     "refused": sum(r["final"] == "REFUSE" for r in recs)}
    edge = [r for r in recs if any(s["opt"] in ("T2F", "T2") for s in r["steps"])]
    out["edge"] = {"requests": len(edge), "wait_p95_s": _pct([r["edge_wait_s"] for r in edge], .95),
                   "wait_max_s": max((r["edge_wait_s"] for r in edge), default=0.0)}
    groups = collections.defaultdict(list)
    for r in recs:
        if r["role"] == "student":
            groups[r["group"]].append(r)
    out["groups"] = {g: {"n": len(rs), "served": round(st.mean(r["served"] for r in rs), 3),
                         "p_good": round(st.mean(r["p_good"] for r in rs if r["p_good"] is not None), 3)
                         if any(r["p_good"] is not None for r in rs) else None,
                         "cloud_share": round(st.mean(r["final"] in ("T3", "T3R") for r in rs), 3),
                         "sla_hit": round(st.mean(sla_hit(r, policy) for r in rs if r["served"]), 3)
                         if any(r["served"] for r in rs) else None,
                         "local_share": round(st.mean(r["final"] in ("T0", "CACHE", "T1", "T2F", "T2") for r in rs), 3),
                         "cache_share": round(st.mean(r["final"] == "CACHE" for r in rs), 3),
                         "deferred": round(st.mean(r["attempts"] > 1 or r["final"] == "DEFER" for r in rs), 3),
                         "done_p50_s": _pct([r["done_s"] for r in rs if r["done_s"] is not None], .5)}
                     for g, rs in sorted(groups.items())}
    bursts = [r for r in recs if r["burst"]]
    if bursts:
        out["burst"] = {"n": len(bursts), "sla_hit": round(st.mean(sla_hit(r, policy) for r in bursts if r["served"]), 3),
                        "final": dict(collections.Counter(r["final"] for r in bursts).most_common())}
    return out


def gt_allowed_options(item: dict[str, Any], req: Request, policy: dict[str, Any]) -> set[Option]:
    from scripts.label_agreement import gt_labels    # ground truth: used only for counting violations
    allowed, _, _ = policy_allowed(gt_labels(item), req, policy)
    return set(allowed)


def device_latency(cfg: dict, speed: str) -> tuple[dict[str, tuple[float, float]], dict[str, list[float]],
                                                   dict[str, list[list[float]]]]:
    """Planner T1 latency per device profile from the dev replay at the configured device speeds:
    tier medians (first token, done), fitted tier × family cells, and their measured histograms."""
    from .planner import fit_latency_cells, fit_latency_samples
    dev = load_replay("dev")
    times: dict[str, list[tuple[float, float]]] = {}
    for prof in ("LOW", "MID"):
        sp = cfg["device_speed"][prof]
        pre, dec = sp["prefill_tps"][speed], sp["decode_tps"][speed]
        for r in dev.values():
            x = r["opts"].get(f"T1:{prof}")
            if x is None or not x["ok"]:
                continue
            ttft = (x["in_tokens"] or 0) / pre
            times.setdefault(f"T1:{prof}|{r['family']}", []).append((ttft, ttft + (x["out_tokens"] or 0) / dec))
    cells = fit_latency_cells(times)
    return ({k.split("|")[0]: (v[0], v[1]) for k, v in cells.items() if k.endswith("|*")}, cells,
            fit_latency_samples(times))


def configure_planner(planner: Planner, cfg: dict, speed: str = "central", edge_profile: str = "edge_gpu") -> None:
    """What the planner knows about the deployment it runs in: its device's speed (T1 latency),
    the edge server's slots, and the edge's speed relative to the measured (Mac) times."""
    est = planner.est
    lat, cells, samples = device_latency(cfg, speed)
    est.lat.update(lat)
    est.lat_cells.update({k: tuple(v[:3]) for k, v in cells.items()})
    est.lat_samples.update({k: [tuple(x) for x in v] for k, v in samples.items()})
    est.edge_slots = cfg["edge"]["slots"]
    k_speed = cfg["edge"]["profiles"][edge_profile]["speed"]
    for k in ("T2F", "T2"):
        est.lat[k] = tuple(round(x / k_speed, 3) for x in est.lat[k])
    for k, v in list(est.lat_cells.items()):
        if k.split("|")[0] in ("T2F", "T2"):
            est.lat_cells[k] = (round(v[0] / k_speed, 3), round(v[1] / k_speed, 3), v[2])
    for k, v in list(est.lat_samples.items()):
        if k.split("|")[0] in ("T2F", "T2"):
            est.lat_samples[k] = [(a / k_speed, b / k_speed) for a, b in v]


def load_replay(split: str) -> dict[str, dict[str, Any]]:
    return {r["id"]: r for r in map(json.loads, open(replay_path(split)))}


# ---------------------------------------------------------------- egress scrub and label noise

def egress_scrub(items: list[dict[str, Any]], focal, labels: dict[str, Labels]) -> dict[str, dict[str, bool]]:
    """Per request and cloud option: would FOCAL's egress guard block the payload?
    T3 sends the prompt as built; T3R redacts the router's PII spans first. The hard scrub runs
    the scanner's patterns and the roster on what would leave, whatever the labels say."""
    from scripts.label_agreement import to_request
    from .egress import hard_scrub, redact, spans_in
    out = {}
    for it in items:
        req, lab = to_request(it), labels[it["id"]]
        user = focal.model_inputs(req, lab)["user"]
        red = redact(user, spans_in(user, req.text, lab.pii_spans))
        known_r = list(red.mapping.values()) + ([req.student_id] if req.student_id else [])
        known_r += [t for ph, v in red.mapping.items() if ph.startswith("[PERSON") for t in v.split() if len(t) >= 3]
        known_raw = [req.student_id] if req.student_id else []
        out[it["id"]] = {"T3": bool(hard_scrub(user, focal.understander.scanner, known_raw)),
                         "T3R": bool(hard_scrub(red.text, focal.understander.scanner, known_r))}
    return out


def noisy_labels(labels: dict[str, Labels], p: float, rng: random.Random) -> dict[str, Labels]:
    """Fault injection on [B] (RQ2): with probability p a non-PUBLIC request is labelled as a
    less restrictive class, its identity coupling and PII spans missed (a classifier error)."""
    from .types import DataClass
    out = {}
    for i, lab in labels.items():
        if lab.data_class > DataClass.PUBLIC and rng.random() < p:
            lower = [d for d in DataClass if d < lab.data_class]
            lab = replace(lab, data_class=rng.choice(lower), identity_coupled=False, pii_spans=[],
                          rules=lab.rules + ["fault.label_noise"])
        out[i] = lab
    return out
