"""Load policy and cost configuration."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "configs"


def load_yaml(name: str) -> dict[str, Any]:
    with open(CONFIG_DIR / name) as f:
        return yaml.safe_load(f)


def load_policy(path: str | Path | None = None) -> dict[str, Any]:
    if path is None:
        pol = load_yaml("policy.yaml")
    else:
        with open(path) as f:
            pol = yaml.safe_load(f)
    # Sensitivity sweep only (scripts/bar_sweep.sh): shift every quality bar by FOCAL_BAR_SHIFT.
    shift = float(os.environ.get("FOCAL_BAR_SHIFT", "0") or 0)
    if shift and "quality_bar" in pol:
        pol["quality_bar"] = {k: round(min(0.95, max(0.0, v + shift)), 3) for k, v in pol["quality_bar"].items()}
    return pol


def load_costs() -> dict[str, Any]:
    return load_yaml("costs.yaml")


def load_dotenv() -> None:
    """Load KEY=VALUE lines from the repo .env. Existing environment variables win."""
    path = ROOT / ".env"
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value
