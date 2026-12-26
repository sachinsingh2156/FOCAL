"""Core types for FOCAL."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, IntEnum
from typing import Any


class DataClass(IntEnum):
    """Ordered so that max() gives the most restrictive class."""
    PUBLIC = 0
    INSTITUTIONAL = 1
    PERSONAL = 2
    SENSITIVE = 3


class Stakes(IntEnum):
    LOW = 0
    MEDIUM = 1
    HIGH = 2


class LatencyClass(str, Enum):
    INTERACTIVE = "INTERACTIVE"
    NEAR = "NEAR"
    BATCH = "BATCH"


class Conn(str, Enum):
    GOOD = "GOOD"
    DEGRADED = "DEGRADED"
    INTERMITTENT = "INTERMITTENT"
    OFFLINE = "OFFLINE"


class Option(str, Enum):
    CACHE = "CACHE"
    T0 = "T0"
    T1 = "T1"
    T2F = "T2F"     # fast edge: non-reasoning model for interactive work
    T2 = "T2"       # deep edge: reasoning model
    T3 = "T3"
    T3R = "T3R"
    DEFER = "DEFER"
    HUMAN = "HUMAN"
    REFUSE = "REFUSE"


# Order used for cascades: cheapest / most local first.
CASCADE_ORDER = [Option.CACHE, Option.T0, Option.T1, Option.T2F, Option.T2, Option.T3R, Option.T3]
MODEL_OPTIONS = {Option.T1, Option.T2F, Option.T2, Option.T3, Option.T3R}
EDGE_OPTIONS = {Option.T2F, Option.T2}     # same on-premises server, same LAN, same admission queue
CLOUD_OPTIONS = {Option.T3, Option.T3R}
SINK_OPTIONS = [Option.DEFER, Option.HUMAN, Option.REFUSE]


@dataclass
class Device:
    profile: str = "MID"            # LOW | MID | NONE
    ram_free_gb: float = 8.0
    battery: float = 1.0
    local_models: tuple[str, ...] = ("qwen2.5:3b",)


@dataclass
class SystemState:
    conn: Conn = Conn.GOOD
    lan_up: bool = True
    device: Device = field(default_factory=Device)
    edge_queue: int = 0
    edge_admission_limit: int = 16
    budget_usd: float = 1.0
    budget_floor_usd: float = 0.05
    bar_boost: float = 0.0          # equity manager: raise this group's quality bar


@dataclass
class Request:
    """A request with app-declared fields. Inferred fields are filled by [B]."""
    text: str
    role: str = "student"                       # student | teacher | admin
    app_task: str | None = None                 # optional app-declared task type
    app_data_class: DataClass | None = None     # optional app-declared class
    mode: str = "normal"                        # normal | exam
    question_id: str | None = None              # for answer-key lookups
    attachments: dict[str, Any] = field(default_factory=dict)  # e.g. {"code":..., "tests":...}
    student_id: str | None = None
    course: str = "general"
    trace: str = ""
    # Chat . Earlier turns, oldest first: {"role": "user"|"assistant", "content"}.
    # context_labels: the conversation's labels so far (most restrictive of its earlier turns).
    # Both empty for single requests, which then behave exactly as before.
    history: list[dict[str, str]] = field(default_factory=list)
    context_labels: dict[str, Any] | None = None


@dataclass
class Labels:
    """Output of [B] Understand, after the label safety rules."""
    task: str
    task_conf: float
    data_class: DataClass
    identity_coupled: bool
    stakes: Stakes
    latency: LatencyClass
    difficulty: float
    t0_tool: str | None
    pii_spans: list[tuple[int, int, str]]        # (start, end, type)
    safeguarding: bool
    rules: list[str] = field(default_factory=list)   # why the labels are what they are


@dataclass
class TierResult:
    option: Option
    text: str
    ok: bool = True                       # runtime success (not quality)
    ttft_ms: float = 0.0
    total_ms: float = 0.0
    in_tokens: int = 0
    out_tokens: int = 0
    confidence: float | None = None       # verifier input, 0..1
    served_model: str = ""
    cloud_usd: float = 0.0
    energy_j: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class Verdict:
    accept: bool
    score: float                 # verifier's estimate of quality, 0..1
    verifier: str
    reason: str = ""
