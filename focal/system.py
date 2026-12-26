"""Convenience builder for a FOCAL instance with local Ollama tiers and the cloud tier."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .cache import SemanticCache
from .config import load_costs, load_policy
from .cost import CostModel
from .egress import EgressGuard
from .orchestrator import Focal
from .planner import Estimates, Planner
from .tiers import CloudClient, OllamaClient
from .tools import AnswerKey, MockSIS
from .types import Option
from .understand import Understander
from .verify import DEFAULT_THRESHOLDS, Verifier

T1_MODEL = "qwen2.5:3b"          # device (MID); LOW uses qwen2.5:1.5b
T2F_MODEL = "gemma3:12b"        # fast edge for INTERACTIVE (decided 2 Dec 2026, edge benchmark)
T2_MODEL = "qwen3:30b-a3b"       # deep edge (reasoning), fixed by design review [I8]
from focal.variant import CLOUD_MODEL, FITTED, cloud_client_class  # noqa: E402  FOCAL_CLOUD variant (default gemini-4-carbon)
T3_MODEL = CLOUD_MODEL      # cloud tier: Gemini API (google-genai SDK)


def fitted_thresholds(path: Path, device_profile: str) -> dict[tuple[Option, str], float]:
    """Verifier thresholds from the fitted file; T1 uses its device profile's model."""
    import json
    th = dict(DEFAULT_THRESHOLDS)
    d = json.loads(path.read_text()).get("thresholds", {})
    for tier, fams in d.items():
        if tier.startswith("T1:"):
            if tier != f"T1:{'LOW' if device_profile == 'LOW' else 'MID'}":
                continue
            opt = Option.T1
        else:
            opt = Option(tier)
        for fam, v in fams.items():
            th[(opt, fam)] = v
    return th


def build(students: list[dict[str, Any]] | None = None, answers: dict[str, str] | None = None,
          device_profile: str = "MID", allow_spend: bool = False, run_dir: Path = Path("runs/dev"),
          use_cache: bool = True, policy_path: str | None = None, planner_mode: str = "enumerate",
          estimates: Estimates | None = None, estimates_path: Path | None = FITTED,
          clef: str | None = None, visual: bool = False, clef_verify: bool = False,
          cloud_model: str | None = None, cloud_provider: str | None = None,
          prefer_cloud: bool = False, chat: bool = False) -> Focal:
    """`estimates_path`: fitted estimates and verifier thresholds; None (or a missing file)
    keeps the documented priors and default thresholds. `clef`: a clef model name (e.g.
    "clef-flash") to add the decision model as a judge; `visual`: recognise and answer requests
    for charts, flowcharts, diagrams and 3D models (both added 18 Dec 2026, off by default).
    `cloud_model`/`cloud_provider` ("gemini" or "openrouter"): override the FOCAL_CLOUD variant's
    cloud model (the dashboard uses this); prices come from configs/costs.yaml. `prefer_cloud`:
    try an allowed cloud tier first (dashboard demo; the policy is unchanged). `chat`: the dashboard's
    chat mode (conversation history, longer prompts and answers, larger local context windows)."""
    policy = load_policy(policy_path)
    fitted = estimates_path is not None and Path(estimates_path).exists()
    if estimates is None and fitted:
        estimates = Estimates.load(estimates_path)
    thresholds = fitted_thresholds(Path(estimates_path), device_profile) if fitted else dict(DEFAULT_THRESHOLDS)
    sis = MockSIS(students or [])
    und = Understander(policy, roster=sis.names(), visual=visual)
    t1_model = "qwen2.5:1.5b" if device_profile == "LOW" else T1_MODEL
    cloud_cache = run_dir / "cloud_cache"
    t3_model = cloud_model or T3_MODEL
    pr = load_costs()["cloud"][t3_model]
    prices = dict(price_in=pr["in_per_mtok"], price_out=pr["out_per_mtok"], price_cache_read=pr["cache_read_per_mtok"])
    _CC = cloud_client_class()
    if cloud_provider:
        from .tiers import OpenRouterClient
        _CC = OpenRouterClient if cloud_provider == "openrouter" else CloudClient
    ctx = {}
    if chat:
        from .orchestrator import CHAT_CTX
        ctx = {o: {"num_ctx": CHAT_CTX[o]} for o in (Option.T1, Option.T2F, Option.T2)}
    clients = {
        Option.T1: OllamaClient(t1_model, Option.T1, **ctx.get(Option.T1, {})),
        Option.T2F: OllamaClient(T2F_MODEL, Option.T2F, **ctx.get(Option.T2F, {})),
        Option.T2: OllamaClient(T2_MODEL, Option.T2, **ctx.get(Option.T2, {})),
        Option.T3: _CC(t3_model, Option.T3, cache_dir=cloud_cache, allow_spend=allow_spend, **prices),
        Option.T3R: _CC(t3_model, Option.T3R, cache_dir=cloud_cache, allow_spend=allow_spend, **prices),
    }
    return Focal(policy=policy, clients=clients, understander=und,
                 planner=Planner(policy, estimates, mode=planner_mode),
                 verifier=Verifier(thresholds=thresholds, answer_key=AnswerKey(answers)),
                 egress=EgressGuard(policy, und.scanner, log_path=run_dir / "egress.jsonl"),
                 cost_model=CostModel(device_profile=f"device_{device_profile}" if device_profile != "NONE" else "device_LOW"),
                 cache=SemanticCache() if use_cache else None, sis=sis, audit_path=run_dir / "audit.jsonl",
                 clef=_clef(clef), clef_verify=clef_verify, prefer_cloud=prefer_cloud, chat=chat)


def _clef(model: str | None):
    if not model:
        return None
    from .clef import ClefJudge
    return ClefJudge.load(model=model)
