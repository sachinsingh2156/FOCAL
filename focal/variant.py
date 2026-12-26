"""Cloud-model variant switch: the same experiments with a cheaper cloud model.

FOCAL_CLOUD selects which cloud model's answers the pipeline reads and writes. Unset = the
headline model (gemini-4-carbon), with the original paths, so every earlier result is unchanged.
A variant keeps its own files: runs/cloud_<v>/, runs/judge/cloud_<v>_<split>/,
runs/quality/cloud_<v>_<split>.jsonl, configs/estimates_dev_<v>.json, runs/sim/replay_<split>_<v>.jsonl.
Local tiers, verifier thresholds and the workload are shared.
"""
from __future__ import annotations

import os
from pathlib import Path

MODELS = {"": "gemini-4-carbon", "flash": "gemini-3.8-flash", "lite": "gemini-3.5-flash-lite",
          "haiku": "anthropic/claude-haiku-5.5", "luna": "openai/gpt-6-luna"}
PROVIDER = {"haiku": "openrouter", "luna": "openrouter"}   # others: Gemini API directly
CLOUD = os.environ.get("FOCAL_CLOUD", "").strip()
if CLOUD not in MODELS:
    raise ValueError(f"FOCAL_CLOUD={CLOUD!r}: expected one of {sorted(MODELS)}")
SUF = f"_{CLOUD}" if CLOUD else ""
CLOUD_MODEL = MODELS[CLOUD]
CLOUD_PROVIDER = PROVIDER.get(CLOUD, "gemini")
# FOCAL_CLOUD_PROVIDER=openrouter sends the Gemini calls through OpenRouter (same Google model, "google/<id>").
if os.environ.get("FOCAL_CLOUD_PROVIDER", "").strip() == "openrouter" and CLOUD_PROVIDER != "openrouter":
    CLOUD_PROVIDER = "openrouter"
    CLOUD_MODEL = f"google/{CLOUD_MODEL}"


def cloud_client_class():
    from focal.tiers import CloudClient, OpenRouterClient
    return OpenRouterClient if CLOUD_PROVIDER == "openrouter" else CloudClient
CLOUD_DIR = Path(f"runs/cloud{SUF}")
FITTED = Path(f"configs/estimates_dev{SUF}.json")


def cloud_quality(split: str) -> Path:
    return Path(f"runs/quality/cloud{SUF}_{split}.jsonl")


def replay_path(split: str) -> Path:
    return Path(f"runs/sim/replay_{split}{SUF}.jsonl")
