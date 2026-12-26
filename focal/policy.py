"""[C] Policy engine: deterministic feasibility filter.

Order (DICOMPUTE-style, lexicographic): policy -> capability -> reachability -> resources.
Every removal records a rule id, so the audit log can explain each decision.
This module never calls a model.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .types import (CASCADE_ORDER, CLOUD_OPTIONS, EDGE_OPTIONS, Conn, DataClass, Labels, Option,
                    Request, SystemState)

T1_MAX_CONTEXT_TOKENS = 4096
T1_MIN_BATTERY = 0.15
T1_MIN_RAM_GB = {"LOW": 1.5, "MID": 3.0}


@dataclass
class PolicyDecision:
    allowed: list[Option]                     # feasible options, cascade order
    rules: list[str] = field(default_factory=list)
    human_required: bool = False              # plan must end in HUMAN (or include it)
    safeguarding: bool = False
    sinks: list[Option] = field(default_factory=list)   # fail-closed order

    @property
    def empty(self) -> bool:
        return not self.allowed


def _approx_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def policy_allowed(labels: Labels, req: Request, policy: dict[str, Any]) -> tuple[set[Option], list[str], bool]:
    """Stage 1: what the rules allow, ignoring the current state."""
    rules: list[str] = []
    cls = labels.data_class.name
    cls_cfg = policy["classes"][cls]
    allowed = {Option[o] for o in cls_cfg["allow"]}
    rules.append(f"class.{cls}.allow")

    if labels.data_class == DataClass.INSTITUTIONAL and cls_cfg.get("T3_if_dpa"):
        if policy["vendors"]["cloud_main"].get("dpa_signed"):
            allowed.add(Option.T3)
            rules.append("class.INSTITUTIONAL.T3_dpa")

    # The cache holds PUBLIC answers only.
    if labels.data_class != DataClass.PUBLIC:
        allowed.discard(Option.CACHE)

    if labels.identity_coupled:
        for o in policy["identity_coupled"]["deny"]:
            if Option[o] in allowed:
                allowed.discard(Option[o])
                rules.append(f"identity_coupled.deny.{o}")

    mode_cfg = policy.get("modes", {}).get(req.mode)
    if mode_cfg:
        for o in mode_cfg.get("deny", []):
            if Option[o] in allowed:
                allowed.discard(Option[o])
                rules.append(f"mode.{req.mode}.deny.{o}")
        if not mode_tool_ok(mode_cfg, labels.t0_tool) and Option.T0 in allowed:
            allowed.discard(Option.T0)
            rules.append(f"mode.{req.mode}.tools.{labels.t0_tool}")

    human_required = labels.task in policy.get("human_required_tasks", [])
    if human_required:
        rules.append(f"task.{labels.task}.human_required")

    return allowed, rules, human_required


# T0 tool → the name a mode's `tools` list uses. The safeguarding template is always allowed.
MODE_TOOL_NAME = {"math": "calculator", "sandbox": "code_runner", "answer_key": "answer_key", "sis": "records"}


def mode_tool_ok(mode_cfg: dict[str, Any], t0_tool: str | None) -> bool:
    """A mode with a `tools` list (exam: calculator only) lets T0 run only those tools."""
    if "tools" not in mode_cfg or t0_tool in (None, "template"):
        return True
    return MODE_TOOL_NAME.get(t0_tool, t0_tool) in mode_cfg["tools"]


def decide(labels: Labels, req: Request, state: SystemState, policy: dict[str, Any]) -> PolicyDecision:
    sinks = [Option[s] for s in policy["fail_closed"]]

    # Safeguarding overrides everything.
    if labels.safeguarding:
        return PolicyDecision(allowed=[Option.T0], rules=["safeguarding.route.HUMAN",
                              "safeguarding.reply.T0_template"], human_required=True,
                              safeguarding=True, sinks=sinks)

    allowed, rules, human_required = policy_allowed(labels, req, policy)

    # Stage 2: capability.
    if labels.t0_tool is None:
        allowed.discard(Option.T0)
    if Option.T1 in allowed:
        if state.device.profile == "NONE" or not state.device.local_models:
            allowed.discard(Option.T1)
            rules.append("capability.T1.no_local_model")
        elif _approx_tokens(req.text) > T1_MAX_CONTEXT_TOKENS:
            allowed.discard(Option.T1)
            rules.append("capability.T1.context")

    # Stage 3: reachability. The edge is on the LAN; the cloud needs the WAN.
    for o in sorted(EDGE_OPTIONS & allowed, key=CASCADE_ORDER.index):
        if not state.lan_up:
            allowed.discard(o)
            rules.append(f"reach.{o.value}.lan_down")
    if state.conn == Conn.OFFLINE:
        for o in CLOUD_OPTIONS:
            if o in allowed:
                allowed.discard(o)
                rules.append(f"reach.{o.value}.offline")

    # Stage 4: resources.
    if Option.T1 in allowed:
        d = state.device
        if d.battery < T1_MIN_BATTERY or d.ram_free_gb < T1_MIN_RAM_GB.get(d.profile, 3.0):
            allowed.discard(Option.T1)
            rules.append("resource.T1.device")
    for o in sorted(EDGE_OPTIONS & allowed, key=CASCADE_ORDER.index):
        if state.edge_queue >= state.edge_admission_limit:
            allowed.discard(o)
            rules.append(f"resource.{o.value}.admission")
    if state.budget_usd <= state.budget_floor_usd:
        for o in CLOUD_OPTIONS:
            if o in allowed:
                allowed.discard(o)
                rules.append(f"resource.{o.value}.budget")

    ordered = [o for o in CASCADE_ORDER if o in allowed]
    if not ordered:
        rules.append("fail_closed")
    return PolicyDecision(allowed=ordered, rules=rules, human_required=human_required, sinks=sinks)


def check_egress(labels: Labels, req: Request, policy: dict[str, Any], option: Option) -> tuple[bool, str]:
    """Policy re-check used by the egress guard on every attempt, including retries."""
    if labels.safeguarding:
        return False, "egress.deny.safeguarding"
    allowed, _, _ = policy_allowed(labels, req, policy)
    if option not in allowed:
        return False, f"egress.deny.{option.value}.{labels.data_class.name}"
    return True, "egress.allow"
