"""FOCAL pipeline [A]–[H].

[A] ingress -> [B] understand -> [C] policy -> [D] plan -> [E] execute -> [F] verify ->
[H] respond + audit. [G] (state) is passed in as SystemState; in experiments it comes
from the discrete-event simulator.

Live execution is sequential. A plan marked speculative is recorded as such; its timing is
modelled in the simulator, which is where reported latencies come from.
"""
from __future__ import annotations

import json
import time
import traceback
import uuid
from dataclasses import dataclass, field, is_dataclass, replace
from pathlib import Path
from typing import Any, Callable

from . import prompts, tools, visual
from .cache import SemanticCache
from .cost import CostModel
from .egress import EgressBlocked, EgressGuard
from .planner import Planner
from .policy import PolicyDecision, decide
from .taxonomy import spec
from .tiers import CloudSpendBlocked
from .taxonomy import RENDERER
from .types import CLOUD_OPTIONS, DataClass, Labels, Option, Request, SystemState, TierResult
from .understand import Understander
from .verify import Verifier

HUMAN_MINUTES = {"safeguarding": 15.0, "iep_notes": 20.0, "wellbeing": 15.0, "high_stakes_audit": 3.0,
                 "below_floor": 5.0, "fail_closed": 5.0}
HUMAN_DELAY_MIN = {"safeguarding": 10.0, "default": 240.0}
CONTEXT_TASKS = {"study_plan", "report_comments", "code_debug"}   # T0 supplies data/test output; a model writes
# Visual tasks: which tiers may write each kind of code. The device models are too small
# for code that must parse and draw. gemma3:12b (T2F) wrote valid code for all four renderers in tests.
# qwen3 (T2) wrote a correct flowchart, but on an SVG diagram and a three.js scene it reasoned through
# its whole token budget (4,500-5,000 tokens) without writing any code, so it is not offered those.
VISUAL_TIERS = {"chart": {Option.T2F, Option.T2, Option.T3, Option.T3R},
                "mermaid": {Option.T2F, Option.T2, Option.T3, Option.T3R},
                "svg": {Option.T2F, Option.T3, Option.T3R}, "threejs": {Option.T2F, Option.T3, Option.T3R}}
VISUAL_MAX_TOKENS = {"chart": 1200, "mermaid": 1000, "svg": 3000, "threejs": 2500}
# Cloud APIs count hidden reasoning inside max_tokens (local reasoning models get think_budget on top).
# With 3000 tokens, gemini-3.8-flash spent about 2,600 on thinking and cut a plant-cell SVG off
# mid-drawing , so cloud tiers get this allowance on top for visual code.
CLOUD_VISUAL_THINK = 4096
# ...and at "medium" it still thought through 7,000 tokens, so visual code asks the cloud for "low"
# reasoning: the design rules in the prompt already do the planning.
CLOUD_VISUAL_EFFORT = "low"
# Chat mode : each tier's context window and longest answer, in tokens. A tier
# whose window cannot hold the prompt plus the answer is skipped (rule capability.<tier>.context).
CHAT_CTX = {Option.T1: 8192, Option.T2F: 16384, Option.T2: 16384, Option.T3: 131072, Option.T3R: 131072}
CHAT_MAX_TOKENS = {Option.T1: 2048, Option.T2F: 4096, Option.T2: 4096, Option.T3: 8192, Option.T3R: 8192}
CHAT_HISTORY_CHARS = 24000          # earlier turns sent with a message: about 6k tokens, newest first
# What happens to an answer that no permitted model could get past the final check (policy: final_check,
# 26 Dec 2026). SHOW is the behaviour before that date, which the recorded results use: the answer is
# returned with the flag "unverified".
FINAL_CHECK_ACTIONS = ("HUMAN", "DEFER", "REFUSE", "SHOW")
TIER_ORDER = (Option.T1, Option.T2F, Option.T2, Option.T3R, Option.T3)      # weakest to strongest
WITHHELD_TEXT = {
    "HUMAN": "The answer that was prepared did not pass its final check, so it is not shown. "
             "A member of staff will look at your question.",
    "DEFER": "The answer that was prepared did not pass its final check, so it is not shown. "
             "Please ask again later.",
    "REFUSE": "The answer that was prepared did not pass its final check, so it is not shown. "
              "Please ask your teacher, or try asking in a different way."}
Emit = Callable[[str, dict], None]


class Cancelled(Exception):
    """The user pressed stop."""


def _approx_tokens(text: str) -> int:
    return len(text) // 4 + 1


@dataclass
class Response:
    answer: str
    final: str
    flags: list[str]
    record: dict[str, Any]
    draft: str | None = None         # a withheld answer: for staff only, never for the person who asked


@dataclass
class Focal:
    policy: dict[str, Any]
    clients: dict[Option, Callable[..., TierResult]]
    understander: Understander
    planner: Planner
    verifier: Verifier
    egress: EgressGuard
    cost_model: CostModel = field(default_factory=CostModel)
    cache: SemanticCache | None = None
    sis: tools.MockSIS | None = None
    audit_path: Path | None = None
    helpline: str | None = None
    clef: Any = None                 # focal.clef.ClefJudge, optional judge
    clef_verify: bool = False        # use clef's answer check to accept/escalate (else record it only)
    prefer_cloud: bool = False       # dashboard demo: try a cloud tier first whenever the policy allows one
    chat: bool = False               # dashboard chat: chat prompts, conversation history, long answers
    staff_inbox: bool = True         # False: no member of staff would see a referral, so do not promise one
    staff_alert: Callable[[Request], bool] | None = None   # chat app: stores a safeguarding alert; True once stored

    def __post_init__(self) -> None:
        for stakes in ("LOW", "MEDIUM", "HIGH"):
            if self._final_check_action(stakes) not in FINAL_CHECK_ACTIONS:
                raise ValueError(f"policy final_check.failed.{stakes} must be one of {', '.join(FINAL_CHECK_ACTIONS)}")

    def _final_check_action(self, stakes: str) -> str:
        """Fails closed: a policy that does not mention the final check withholds and refers to staff."""
        return str(((self.policy.get("final_check") or {}).get("failed") or {}).get(stakes, "HUMAN"))

    @property
    def show_drafts(self) -> bool:
        """May the person read an answer while it is being written, before it has been checked?"""
        return bool((self.policy.get("final_check") or {}).get("show_drafts", False))

    def _stronger_tiers(self, steps: list[Option], models: list[Option]) -> list[Option]:
        """Permitted tiers above the plan's last one, tried only if every planned answer fails its check."""
        if not steps or not (self.policy.get("final_check") or {}).get("try_stronger_tiers", True):
            return []
        extra: list[Option] = []
        for o in TIER_ORDER[TIER_ORDER.index(steps[-1]) + 1:]:
            if o in models and o not in steps and not (o in CLOUD_OPTIONS
                                                       and any(x in CLOUD_OPTIONS for x in [*steps, *extra])):
                extra.append(o)
        return extra

    # ---------------------------------------------------------------- public

    def model_inputs(self, req: Request, labels: Labels) -> dict[str, Any]:
        """The exact prompt FOCAL would send to a model tier for this request (used by the
        measurement runner, so measured outputs match what the live system would get)."""
        family = spec(labels.task).family
        hint_mode = labels.task == "socratic_hint" or req.mode == "exam"
        reference, context, t0_answer = None, None, None
        if labels.t0_tool and labels.t0_tool != "template":
            t0_answer = self._run_t0(labels, req).get("answer")
            if t0_answer is not None:
                if labels.task in CONTEXT_TASKS:
                    context = t0_answer
                elif hint_mode or family != "exact":
                    reference = t0_answer
        return {"family": family, "hint_mode": hint_mode, "system": prompts.system_for(family, hint_mode),
                "user": prompts.user_prompt(req.text, context), "reference": reference, "t0_answer": t0_answer}

    def handle(self, req: Request, state: SystemState, emit: Emit | None = None,
               render: Callable[[str, str, str], dict | None] | None = None,
               cancel: Callable[[], bool] | None = None) -> Response:
        """emit(event, data): live events for the dashboard (understand, policy, plan, token...).
        render(trace, renderer, code): draws a visual answer and returns {"ok", "error", "png"}
        or None; used to check visual answers after rendering. cancel(): True once the user pressed
        stop. All optional; without them the pipeline behaves exactly as before. req.history and
        req.context_labels (chat) are empty for single requests."""
        req.trace = req.trace or uuid.uuid4().hex[:12]                      # [A]
        t_start = time.perf_counter()

        def ev(event: str, /, **data: Any) -> None:
            if emit is not None:
                emit(event, {"trace": req.trace, "t_ms": round((time.perf_counter() - t_start) * 1000, 1), **data})

        ev("request", text=req.text, role=req.role, mode=req.mode, student_id=req.student_id,
           state={"conn": state.conn.value, "device": state.device.profile, "edge_queue": state.edge_queue,
                  "lan_up": state.lan_up},
           cloud_on=bool(getattr(self.clients.get(Option.T3), "allow_spend", False)))
        labels = self.understander(req)                                     # [B]
        ev("understand", source="rules", **self._labels_view(labels))
        if self.clef is not None:
            labels = self._clef_understand(req, labels, ev)
        if req.history or req.context_labels:
            labels = self._apply_context(req, labels, ev)
        use_cache = self.cache is not None and not req.history    # an answer in context is not reusable
        dec = decide(labels, req, state, self.policy)                       # [C]
        ev("policy", allowed=[o.value for o in dec.allowed], rules=dec.rules, human_required=dec.human_required,
           safeguarding=dec.safeguarding)
        rec = self._base_record(req, labels, dec, state)

        if dec.safeguarding:
            staff = self._alert_staff(req)
            ans = tools.safeguarding_reply(self.helpline, staff)
            rec["steps"].append({"tier": "T0", "tool": "template", "verdict": "accept", "ms": 0.0})
            ev("t0", tool="template", verdict="accept", note="safeguarding: fixed caring reply, "
               + {"told": "counsellor alerted", "alert": "alert stored for the staff page",
                  "none": "nobody is notified (no alert was stored)"}[staff])
            flags = ["human-review", "safeguarding"] + (["staff-alerted"] if staff == "alert" else [])
            return self._finish(rec, ans, "HUMAN", flags, t_start,
                                human=("safeguarding", HUMAN_DELAY_MIN["safeguarding"]), ev=ev)

        family = spec(labels.task).family
        hint_mode = labels.task == "socratic_hint" or req.mode == "exam"
        reference, context = None, None

        # T0: exact answerer, or data provider for context tasks.
        if Option.T0 in dec.allowed and labels.t0_tool:
            t0 = self._run_t0(labels, req)
            rec["steps"].append(t0["step"])
            ev("t0", **t0["step"], answer=t0.get("answer"),
               use=("context" if labels.task in CONTEXT_TASKS else "reference" if (hint_mode or family != "exact")
                    else "final") if t0.get("answer") is not None else None)
            if t0.get("answer") is not None:
                if labels.task in CONTEXT_TASKS:
                    context = t0["answer"]
                elif hint_mode or family != "exact":
                    reference = t0["answer"]
                else:
                    if use_cache and labels.data_class.name == "PUBLIC":
                        self.cache.put(req.text, t0["answer"], labels.data_class, "tool", req.course)
                    return self._finish(rec, t0["answer"], "T0", [], t_start, ev=ev)

        # CACHE.
        if (Option.CACHE in dec.allowed and use_cache and not hint_mode and family != "visual"
                and not self.prefer_cloud):
            t = time.perf_counter()
            hit = self.cache.get(req.text, req.course)
            rec["steps"].append({"tier": "CACHE", "hit": hit is not None, "ms": (time.perf_counter() - t) * 1000})
            ev("cache", hit=hit is not None, ms=round((time.perf_counter() - t) * 1000, 1))
            if hit is not None:
                return self._finish(rec, hit.answer, "CACHE", [], t_start, ev=ev)

        models = [o for o in dec.allowed if o not in (Option.CACHE, Option.T0) and o in self.clients]
        renderer = RENDERER.get(labels.task)
        if renderer:
            models = [o for o in models if o in VISUAL_TIERS[renderer]]

        system = visual.system_for(renderer) if renderer else prompts.system_for(family, hint_mode, chat=self.chat)
        n_hist = n_left = 0
        user = prompts.user_prompt(req.text, context)
        if self.chat and req.history:
            user, n_hist, n_left = prompts.chat_prompt(user, req.history, CHAT_HISTORY_CHARS)
        too_long: list[str] = []
        cloud_off: list[str] = []
        if self.chat:
            # In a chat the cloud switch decides up front: planning a cloud tier only to be stopped
            # at the spend check would leave the user with a deferred answer instead of a local one.
            for o in [o for o in models if o in CLOUD_OPTIONS]:
                if not getattr(self.clients.get(o), "allow_spend", True):
                    models.remove(o)
                    cloud_off.append(o.value)
                    dec.rules.append(f"settings.{o.value}.cloud_switched_off")
            for o in list(models):
                out = (VISUAL_MAX_TOKENS[renderer] + (CLOUD_VISUAL_THINK if o in CLOUD_OPTIONS else 0)) if renderer \
                    else CHAT_MAX_TOKENS.get(o, 2048)
                think = getattr(self.clients.get(o), "think_budget", 0) if getattr(self.clients.get(o), "reasoning", False) else 0
                if _approx_tokens(system + user) + out + think > CHAT_CTX.get(o, 10 ** 9):
                    models.remove(o)
                    too_long.append(o.value)
                    dec.rules.append(f"capability.{o.value}.context")
        ev("prompt", system=system, user=user[:30000], chars=len(user), approx_tokens=_approx_tokens(system + user),
           history_turns=n_hist, history_left_out=n_left, too_long_for=too_long, cloud_off=cloud_off)
        if not models:
            return self._fail_closed(rec, labels, dec, t_start, ev=ev)

        plan = self.planner.plan(models, labels, state, dec.human_required)        # [D]
        if renderer:
            # No quality or latency estimates exist yet for visual code, so the planner's fallback
            # numbers say little: use the plain cascade, cheapest capable tier first.
            plan.steps = [o for o in (Option.T2F, Option.T2, Option.T3R, Option.T3) if o in models
                          and not (o == Option.T3R and Option.T3 in models)]
            plan.reason = "visual_cascade (no measured estimates for visual code yet)"
        if self.prefer_cloud:
            # Demo switch: the policy still decides which cloud tiers exist for this request;
            # this only moves an allowed one to the front. Local tiers stay as the fallback.
            cloud = [o for o in (Option.T3, Option.T3R) if o in models]
            if cloud:
                plan.steps = [cloud[0]] + [o for o in plan.steps if o not in CLOUD_OPTIONS]
                plan.speculative = False
                plan.reason = f"prefer_cloud ({cloud[0].value} allowed by policy; local tiers as fallback)"
            else:
                plan.reason = f"prefer_cloud, but the policy allows no cloud tier here; {plan.reason}"
        rec["plan"] = [o.value for o in plan.steps]
        backup = self._stronger_tiers(plan.steps, models)
        rec["backup"] = [o.value for o in backup]
        steps = plan.steps + backup
        rec["plan_reason"] = plan.reason
        rec["speculative"] = plan.speculative
        rec["skips"] = plan.skips
        if plan.score:
            rec["plan_score"] = {"cost": round(plan.score.cost, 6), "q": round(plan.score.quality, 3),
                                 "p_ttft_ok": plan.score.p_ttft_ok, "p_done_ok": plan.score.p_done_ok}
        ev("plan", steps=rec["plan"], backup=rec["backup"], reason=plan.reason, speculative=plan.speculative, skips=plan.skips,
           score=rec.get("plan_score"), candidates=[o.value for o in models],
           renderer=visual.NAMES.get(renderer) if renderer else None)

        max_tokens = VISUAL_MAX_TOKENS[renderer] if renderer else None
        final_res, final_opt = None, None
        final_text: str | None = None
        accepted = False
        flags: list[str] = []
        rejected: dict[str, str] = {}              # why final_text failed its check
        show = self.show_drafts
        for i, opt in enumerate(steps):                                              # [E]
            client = self.clients[opt]
            if cancel is not None and cancel():
                break
            ev("tier_start", tier=opt.value, model=getattr(client, "model", opt.value), attempt=i + 1,
               of=len(steps), cloud=opt in CLOUD_OPTIONS)
            partial: list[str] = []

            def on_tok(kind: str, d: str, _o: str = opt.value, _p: list = partial) -> None:
                if cancel is not None and cancel():
                    raise Cancelled()
                if kind == "text":
                    _p.append(d)
                if show:
                    ev("token", tier=_o, kind=kind, delta=d)
            tok_cb = on_tok if (emit or cancel) else None
            mt = max_tokens if max_tokens is not None else (CHAT_MAX_TOKENS.get(opt) if self.chat else None)
            if renderer and mt is not None and opt in CLOUD_OPTIONS:
                mt += CLOUD_VISUAL_THINK
            try:
                res = self._call(opt, labels, req, system, user, max_tokens=mt, on_token=tok_cb,
                                 effort=CLOUD_VISUAL_EFFORT if renderer else None,
                                 on_send=lambda sys_, payload, _o=opt.value, _m=getattr(client, "model", ""): ev(
                                     "egress_send", tier=_o, model=_m, payload=payload[:30000],
                                     changed=payload != user, system_chars=len(sys_)),
                                 on_recv=lambda text, _o=opt.value: ev("cloud_raw", tier=_o, text=text[:30000]))
            except EgressBlocked as e:
                rec["steps"].append({"tier": opt.value, "verdict": "blocked", "rule": e.reason})
                ev("tier_end", tier=opt.value, verdict="blocked", rule=e.reason)
                continue
            except CloudSpendBlocked:
                rec["steps"].append({"tier": opt.value, "verdict": "spend_blocked"})
                ev("tier_end", tier=opt.value, verdict="spend_blocked", rule="cloud spending is switched off")
                continue
            if cancel is not None and cancel():                                        # stopped by the user
                rec["steps"].append({"tier": opt.value, "verdict": "stopped", "ms": round(res.total_ms, 1),
                                     "model": res.served_model})
                ev("tier_end", tier=opt.value, verdict="stopped", rule="stopped by the user",
                   ms=round(res.total_ms, 1), model=res.served_model)
                text = (res.text or "".join(partial).strip()) if show else ""
                return self._finish(rec, text, opt.value, ["stopped"], t_start, ev=ev)
            if res.ok and res.total_ms:                                                # [G] latency refresh
                self.planner.est.observe_latency(opt, state.conn, family, labels.task, res.total_ms / 1000)
            vis = None
            if renderer:
                vis = visual.process(res.text, renderer, req.text)
                v = self._visual_verdict(vis, res, req, renderer, render, ev, opt)
            else:
                v = self.verifier(res, labels, req, family, hint_mode, reference)    # [F]
                if self.clef is not None and opt not in CLOUD_OPTIONS and res.ok and family not in ("exact",):
                    p, ms = self.clef.answer_ok(req.text, res.text)
                    ev("clef_answer", tier=opt.value, p_ok=p, threshold=self.clef.th_answer, ms=round(ms, 1),
                       used=self.clef_verify)
                    if self.clef_verify and p is not None and v.accept and p < self.clef.th_answer:
                        v = type(v)(False, p, "clef", f"clef p_ok={p:.2f} < {self.clef.th_answer}")
            priced = self.cost_model.price(res)
            rec["steps"].append({"tier": opt.value, "verdict": "accept" if v.accept else "escalate",
                                 "verifier": v.verifier, "score": round(v.score, 3), "conf": res.confidence,
                                 "ttft_ms": round(res.ttft_ms, 1), "ms": round(res.total_ms, 1),
                                 "model": res.served_model, "in_tok": res.in_tokens, "out_tok": res.out_tokens,
                                 **{k: round(x, 6) for k, x in priced.items()},
                                 **({"egress": res.meta["egress"]} if "egress" in res.meta else {}),
                                 **({"served_by_other_model": True} if res.meta.get("served_by_other_model") else {})})
            if vis is not None:
                rec["steps"][-1]["visual"] = vis.summary()
            ev("tier_end", tier=opt.value, verdict="accept" if v.accept else "escalate", verifier=v.verifier,
               score=round(v.score, 3), detail=v.reason, conf=res.confidence,
               ttft_ms=round(res.ttft_ms, 1), ms=round(res.total_ms, 1), model=res.served_model,
               in_tok=res.in_tokens, out_tok=res.out_tokens, cost={k: round(x, 6) for k, x in priced.items()},
               egress=res.meta.get("egress"), error=res.meta.get("error"),
               cached_response=bool(res.meta.get("cached_response")),
               next=steps[i + 1].value if (not v.accept and i + 1 < len(steps)) else None)
            if res.ok and res.text and (vis is None or vis.code is not None):
                final_res, final_opt = res, opt
                final_text = vis.answer() if vis is not None else res.text
                rejected = {} if v.accept else {"tier": opt.value, "verifier": v.verifier, "reason": v.reason}
            if v.accept:
                accepted = True
                if v.verifier == "tool" and use_cache:
                    self.cache.put(req.text, res.text, labels.data_class, "tool", req.course)
                break
            if i + 1 < len(steps):
                ev("retract", tier=opt.value, reason=v.verifier)

        if final_res is None:
            if cancel is not None and cancel():
                return self._finish(rec, "", "REFUSE", ["stopped"], t_start, ev=ev)
            return self._fail_closed(rec, labels, dec, t_start, ev=ev)
        if not accepted:
            action = self._final_check_action(labels.stakes.name)
            if action != "SHOW" or rejected.get("verifier") == "safety":     # unsafe text is never shown
                return self._withhold(rec, final_text or final_res.text, rejected, action, t_start, ev)
            flags.append("unverified")          # best available answer, verifier not satisfied
        human = None
        if plan.human:
            key = labels.task if labels.task in HUMAN_MINUTES else "below_floor"
            human = (key, HUMAN_DELAY_MIN["default"])
            flags.append("human-review")
        return self._finish(rec, final_text or final_res.text, final_opt.value, flags, t_start, human=human, ev=ev)

    # ---------------------------------------------------------------- clef and visuals

    @staticmethod
    def _labels_view(labels: Labels) -> dict[str, Any]:
        return {"task": labels.task, "task_conf": round(labels.task_conf, 2), "family": spec(labels.task).family,
                "data_class": labels.data_class.name, "identity_coupled": labels.identity_coupled,
                "stakes": labels.stakes.name, "latency": labels.latency.value, "t0_tool": labels.t0_tool,
                "safeguarding": labels.safeguarding, "pii": [s[2] for s in labels.pii_spans],
                "difficulty": labels.difficulty, "rules": list(labels.rules)}

    def _clef_understand(self, req: Request, labels: Labels, ev: Callable[..., None]) -> Labels:
        """Clef as a second opinion, one call. Its task replaces the rules' task when clef is
        confident (better than the rules on every offline test set). Safeguarding and
        personal data can only make handling stricter, and a changed task never relaxes the
        privacy labels: class, identity coupling and stakes keep the stricter of the two."""
        from .clef import Q_PII, Q_SAFEGUARDING, TASK_CRITERIA
        from .taxonomy import TASKS, VISUAL_TASKS
        rules_task = labels.task
        crit = {t: d for t, d in TASK_CRITERIA.items() if req.role in (TASKS.get(t) or VISUAL_TASKS[t]).roles
                and (self.understander.visual or t in TASKS)}
        qs: dict[str, dict] = {"safeguarding": {"type": "noul", "instructions": Q_SAFEGUARDING},
                               "pii": {"type": "noul", "instructions": Q_PII},
                               "task": {"type": "choice", "instructions": f"What is this {req.role} asking for?",
                                        "criteria": crit}}
        r = self.clef.client.ask(f"A {req.role} wrote this message to a school AI assistant:\n\n{req.text}", qs)
        a = r["answers"]
        sg = (a.get("safeguarding") or {}).get("noul")
        pii = (a.get("pii") or {}).get("noul")
        task = a.get("task") or {}
        p_task = (task.get("probabilities") or {}).get(task.get("choice"), 0) if task.get("choice") else 0
        changes: list[str] = []
        if r["ok"] and task.get("choice") and p_task >= self.clef.th_task and task["choice"] != labels.task:
            old = labels
            rq = Request(**{**req.__dict__, "app_task": task["choice"]})
            labels = self.understander(rq)
            labels.task_conf = round(p_task, 3)
            labels.data_class = max(labels.data_class, old.data_class)
            labels.identity_coupled = labels.identity_coupled or old.identity_coupled
            labels.stakes = max(labels.stakes, old.stakes)
            labels.safeguarding = labels.safeguarding or old.safeguarding
            labels.pii_spans = labels.pii_spans or old.pii_spans
            labels.rules = [x for x in labels.rules if x != "task.app_declared"] + [f"task.clef.{task['choice']}"]
            changes.append(f"task {old.task} → {task['choice']} (clef {p_task:.2f})")
        if r["ok"] and sg is not None and sg >= self.clef.th_safeguarding and not labels.safeguarding:
            labels.safeguarding = True
            labels.task = "wellbeing"
            labels.rules.append("safeguarding.clef")
            changes.append(f"safeguarding raised (clef {sg:.2f})")
        if r["ok"] and pii is not None and pii >= self.clef.th_pii and not labels.pii_spans and not labels.identity_coupled:
            labels.identity_coupled = True
            if labels.data_class < DataClass.PERSONAL:
                labels.data_class = DataClass.PERSONAL
            labels.rules.append("label.clef.pii")
            changes.append(f"personal details suspected (clef {pii:.2f}): kept off the cloud")
        ev("clef_understand", ok=r["ok"], error=r.get("error"), ms=round(r["ms"], 1), model=self.clef.client.model,
           safeguarding=sg, pii=pii, task=task.get("choice"), task_conf=p_task,
           task_top=sorted((task.get("probabilities") or {}).items(), key=lambda kv: -kv[1])[:3],
           rules_task=rules_task,
           thresholds={"safeguarding": self.clef.th_safeguarding, "pii": self.clef.th_pii, "task": self.clef.th_task},
           changes=changes)
        if changes:
            ev("understand", source="rules+clef", **self._labels_view(labels))
        return labels

    def _apply_context(self, req: Request, labels: Labels, ev: Callable[..., None]) -> Labels:
        """Chat: a message is labelled together with the conversation it belongs to. Labels can
        only become stricter: earlier turns' class, identity coupling and safeguarding carry
        forward, and personal data anywhere in the history included with the message counts.
        A short follow-up ("make it shorter") that the rules cannot place takes the previous
        turn's task instead of becoming "unknown"."""
        prior = req.context_labels or {}
        changes: list[str] = []
        before = (labels.task, labels.data_class, labels.identity_coupled)
        prev_task = prior.get("task")
        if (prev_task and prev_task != "unknown" and not labels.safeguarding
                and (labels.task == "unknown" or labels.task_conf < self.understander.conf_min)):
            old = labels
            labels = self.understander(Request(**{**req.__dict__, "app_task": prev_task}))
            labels.data_class = max(labels.data_class, old.data_class)
            # The unknown-task fail-safe no longer applies once the task is known; any other
            # identity coupling of the message itself is kept.
            old_failsafe = "label.failsafe.identity_coupled" in old.rules
            labels.identity_coupled = labels.identity_coupled or (old.identity_coupled and not old_failsafe)
            labels.stakes = max(labels.stakes, old.stakes)
            labels.pii_spans = labels.pii_spans or old.pii_spans
            labels.rules = [x for x in labels.rules if x != "task.app_declared"] + [f"context.task_from_previous.{prev_task}"]
            changes.append(f"task {old.task} → {prev_task} (follow-up to the previous message)")
        hist = "\n".join(m.get("content", "") for m in req.history)
        found: list[str] = []
        if hist:
            hs = self.understander.scanner.scan(hist)
            found = sorted({sp[2] for sp in hs.spans})
            if hs.data_class > labels.data_class:
                labels.data_class = hs.data_class
                changes.append(f"class → {hs.data_class.name} (personal data in earlier messages: {', '.join(found) or 'records'})")
            if found:
                labels.rules.append("context.history_pii:" + ",".join(found))
        if prior.get("data_class"):
            pdc = DataClass[prior["data_class"]]
            if pdc > labels.data_class:
                labels.data_class = pdc
                changes.append(f"class → {pdc.name} (kept from earlier in this conversation)")
                labels.rules.append(f"context.sticky.{pdc.name}")
        if prior.get("safeguarding") and labels.data_class < DataClass.SENSITIVE:
            labels.data_class = DataClass.SENSITIVE
            labels.rules.append("context.safeguarding_earlier")
            changes.append("class → SENSITIVE (a safeguarding concern was raised earlier in this conversation)")
        if prior.get("identity_coupled") and not labels.identity_coupled:
            labels.identity_coupled = True
            labels.rules.append("context.sticky.identity_coupled")
            changes.append("identity-coupled (an earlier message was about a named student)")
        if labels.data_class >= DataClass.PERSONAL and labels.task == "unknown" and found and not labels.identity_coupled:
            labels.identity_coupled = True
            labels.rules.append("label.failsafe.identity_coupled")
            changes.append("identity-coupled (unknown task with personal data in the conversation)")
        ev("context", turns=len(req.history), history_pii=found, prior=prior, changes=changes)
        if (labels.task, labels.data_class, labels.identity_coupled) != before or changes:
            ev("understand", source="rules+context", **self._labels_view(labels))
        return labels

    def _visual_verdict(self, vis: "visual.VisualResult", res: TierResult, req: Request, renderer: str,
                        render: Callable[[str, str, str], dict | None] | None, ev: Callable[..., None], opt: Option):
        from .types import Verdict
        ev("visual_code", tier=opt.value, renderer=visual.NAMES[renderer], code=vis.code, checks=vis.checks,
           removed=vis.removed, ok=vis.ok)
        if not res.ok or not res.text:
            return Verdict(False, 0.0, "runtime", "empty or failed")
        if not vis.ok:
            failed = [c["name"] for c in vis.checks if c.get("required", True) and not c["ok"]]
            return Verdict(False, 0.0, "visual_checks", "failed: " + ", ".join(failed))
        if render is None:
            return Verdict(True, 0.8, "visual_checks", "code checks passed (not rendered here)")
        ev("render_request", tier=opt.value, renderer=visual.NAMES[renderer], fence=visual.FENCE[renderer], code=vis.code)
        rr = render(req.trace, renderer, vis.code or "")
        if rr is None:
            ev("render_result", tier=opt.value, ok=None, note="no renderer answered; code checks only")
            return Verdict(True, 0.7, "visual_checks", "not rendered (no browser attached)")
        if not rr.get("ok"):
            ev("render_result", tier=opt.value, ok=False, error=rr.get("error"))
            return Verdict(False, 0.0, "render", f"render error: {str(rr.get('error'))[:120]}")
        p, ms = (None, 0.0)
        if self.clef is not None and rr.get("png"):
            png = rr["png"].split(",", 1)[-1]
            p, ms = self.clef.image_matches(req.text, png)
        ev("render_result", tier=opt.value, ok=True, p_matches=p, ms=round(ms, 1),
           threshold=self.clef.th_visual if self.clef is not None else None)
        if p is not None and p < self.clef.th_visual:
            return Verdict(False, p, "clef_vision", f"picture does not show what was asked (clef {p:.2f})")
        return Verdict(True, p if p is not None else 0.8, "clef_vision" if p is not None else "render", "rendered")

    # ---------------------------------------------------------------- helpers

    def _call(self, opt: Option, labels: Labels, req: Request, system: str, user: str,
              max_tokens: int | None = None, on_token: Callable[[str, str], None] | None = None,
              on_send: Callable[[str, str], None] | None = None,
              on_recv: Callable[[str], None] | None = None, effort: str | None = None) -> TierResult:
        client = self.clients[opt]
        if effort and opt in CLOUD_OPTIONS and is_dataclass(client) and getattr(client, "effort", effort) != effort:
            client = replace(client, effort=effort)      # a per-call copy; the shared client is unchanged
        kw: dict[str, Any] = {}
        if max_tokens is not None:
            kw["max_tokens"] = max_tokens
        if on_token is not None:
            kw["on_token"] = on_token
        if opt in CLOUD_OPTIONS:
            def call(s: str, u: str) -> TierResult:
                if on_send is not None:        # exactly what leaves the machine, after redaction and scrub
                    on_send(s, u)
                res = client(s, u, **kw)
                if on_recv is not None:        # the cloud's reply before placeholders are restored
                    on_recv(res.text)
                return res
            if self.chat:
                # The chat prompt holds earlier turns and tool data as well as the message, so the
                # personal-data spans are found again on the exact text about to be sent.
                labels = replace(labels, pii_spans=self.understander.scanner.scan(user).spans)
            return self.egress.send(opt, labels, req, system, user, call)
        return client(system, user, **kw)

    def _run_t0(self, labels: Labels, req: Request) -> dict[str, Any]:
        t = time.perf_counter()
        tool = labels.t0_tool
        ans: str | None = None
        err = None
        try:
            if tool == "math":
                mi = tools.math_intent(req.text)
                ans = tools.run_math(mi) if mi else None
            elif tool == "sandbox":
                r = tools.run_code(req.attachments["code"], req.attachments["tests"])
                ans = ("All tests pass." if r["passed"] else "Tests fail:\n" + (r["stderr"] or r["stdout"])[-600:])
            elif tool == "answer_key":
                ref = self.verifier.answer_key.get(req.question_id or "")
                if ref is not None:
                    given = req.attachments.get("answer", "")
                    ok = self.verifier.answer_key.check(req.question_id, given) if given else None
                    ans = ref if ok is None else ("Correct." if ok else f"Not correct. The answer is {ref}.")
            elif tool == "sis" and self.sis is not None and req.student_id:
                si = tools.sis_intent(req.text)
                if labels.task in CONTEXT_TASKS:
                    ans = "\n".join(self.sis.answer(i, req.student_id) for i in ("marks", "attendance"))
                elif si:
                    ans = self.sis.answer(si[0], req.student_id, si[1])
        except tools.ToolError as e:
            err = str(e)
        step = {"tier": "T0", "tool": tool, "verdict": "accept" if ans is not None else "no_answer",
                "ms": round((time.perf_counter() - t) * 1000, 2)}
        if err:
            step["error"] = err
        return {"answer": ans, "step": step}

    def _fail_closed(self, rec: dict[str, Any], labels: Labels, dec: PolicyDecision, t_start: float,
                     ev: Callable[..., None] | None = None) -> Response:
        rules = " ".join(dec.rules)
        if "reach." in rules or "resource." in rules or any(s.get("verdict") in ("blocked", "spend_blocked")
                                                            for s in rec["steps"]):
            ticket = uuid.uuid4().hex[:8]
            return self._finish(rec, f"Your request is queued (ticket {ticket}) and will run when the needed "
                                     f"service is available.", "DEFER", ["deferred"], t_start, ev=ev)
        if dec.human_required or labels.stakes.name == "HIGH":
            return self._finish(rec, "A member of staff will handle this request." if self.staff_inbox else
                                "This request needs a person. Please ask a teacher or another member of staff; "
                                "this chat does not pass it on.", "HUMAN", ["human-review"],
                                t_start, human=("fail_closed", HUMAN_DELAY_MIN["default"]), ev=ev)
        return self._finish(rec, "Sorry, this request cannot be handled under the current policy.", "REFUSE",
                            ["refused"], t_start, ev=ev)

    def _alert_staff(self, req: Request) -> str:
        """Who will see this message: "told" (the app has a staff inbox), "alert" (an alert was stored
        just now) or "none". The reply may only promise what this returns."""
        if self.staff_alert is None:
            return "told" if self.staff_inbox else "none"
        try:
            return "alert" if self.staff_alert(req) else "none"
        except Exception:  # noqa: BLE001  the caring reply must go out even if the alert cannot be stored
            traceback.print_exc()
            return "none"

    def _withhold(self, rec: dict[str, Any], draft: str, rejected: dict[str, str], action: str, t_start: float,
                  ev: Callable[..., None]) -> Response:
        """No answer passed the final check: the person gets a notice, and staff get the draft."""
        if action == "SHOW":                      # an unsafe answer under a policy that shows the others
            action = "HUMAN"
        if action == "HUMAN" and not self.staff_inbox:
            action = "REFUSE"
        rec["withheld"] = rejected                # the audit log keeps the reason, not the text
        human = ("fail_closed", HUMAN_DELAY_MIN["default"]) if action == "HUMAN" else None
        flags = ["withheld", {"HUMAN": "human-review", "DEFER": "deferred", "REFUSE": "refused"}[action]]
        r = self._finish(rec, WITHHELD_TEXT[action], action, flags, t_start, human=human, ev=ev)
        r.draft = draft
        return r

    def _base_record(self, req: Request, labels: Labels, dec: PolicyDecision, state: SystemState) -> dict[str, Any]:
        return {"trace": req.trace, "role": req.role, "task": labels.task, "task_conf": round(labels.task_conf, 2),
                "data_class": labels.data_class.name, "identity_coupled": labels.identity_coupled,
                "stakes": labels.stakes.name, "latency_class": labels.latency.value,
                "difficulty": labels.difficulty, "t0_tool": labels.t0_tool, "safeguarding": labels.safeguarding,
                "conn": state.conn.value, "device": state.device.profile, "edge_queue": state.edge_queue,
                "allowed": [o.value for o in dec.allowed], "rules": labels.rules + dec.rules,
                "plan": [], "skips": [], "steps": []}

    def _finish(self, rec: dict[str, Any], answer: str, final: str, flags: list[str], t_start: float,
                human: tuple[str, float] | None = None, ev: Callable[..., None] | None = None) -> Response:
        rec["final"] = final
        rec["flags"] = flags
        steps = rec["steps"]
        rec["cost"] = {"cloud_usd": round(sum(s.get("cloud_usd", 0) for s in steps), 6),
                       "local_usd": round(sum(s.get("local_usd", 0) for s in steps), 8),
                       "teacher_min": HUMAN_MINUTES.get(human[0], 0.0) if human else 0.0}
        rec["energy_j"] = round(sum(s.get("energy_j", 0) for s in steps), 2)
        rec["human_delay_min"] = human[1] if human else 0.0
        rec["wall_ms"] = round((time.perf_counter() - t_start) * 1000, 1)
        if self.audit_path:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.audit_path, "a") as f:
                f.write(json.dumps(rec, default=str) + "\n")
        if ev is not None:
            ev("final", answer=answer, final=final, flags=flags, cost=rec["cost"], wall_ms=rec["wall_ms"],
               energy_j=rec["energy_j"], steps=rec["steps"], withheld=rec.get("withheld"))
        return Response(answer, final, flags, rec)
