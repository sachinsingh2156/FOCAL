"""Cost model: cloud $, amortised local $, energy, teacher time."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .config import load_costs
from .types import EDGE_OPTIONS, Option, TierResult

SECONDS_PER_YEAR = 365 * 24 * 3600


@dataclass
class CostModel:
    setting: str = "central"
    device_profile: str = "device_MID"
    edge_profile: str = "edge_gpu"
    cfg: dict[str, Any] = field(default_factory=load_costs)

    def _hw(self, profile: str) -> dict[str, Any]:
        return self.cfg["hardware"][profile]

    def _v(self, x: Any) -> float:
        """A figure that is either one number or a {low, central, high} mapping."""
        return float(x[self.setting]) if isinstance(x, dict) else float(x)

    def local_usd_per_busy_s(self, profile: str) -> float:
        h = self._hw(profile)
        price = self._v(h["price_usd"])
        amort = price / (self._v(h["lifetime_years"]) * SECONDS_PER_YEAR * self._v(h["utilisation"]))
        kwh_per_s = self._v(h["power_w"]) / 1000 / 3600
        return amort + kwh_per_s * self._v(self.cfg["electricity_usd_per_kwh"])

    def energy_j(self, profile: str, busy_s: float) -> float:
        return self._v(self._hw(profile)["power_w"]) * busy_s

    def cloud_energy_j(self, out_tokens: float) -> float:
        return self._v(self.cfg["cloud_energy_wh_per_out_token"]) * out_tokens * 3600

    def co2_g(self, energy_j: float) -> float:
        return energy_j / 3.6e6 * self._v(self.cfg["grid_gco2_per_kwh"])

    def price(self, res: TierResult) -> dict[str, float]:
        busy = float(res.meta.get("busy_s", res.total_ms / 1000))
        if res.option == Option.T1:
            p = self.device_profile
        elif res.option in EDGE_OPTIONS:
            p = self.edge_profile
        else:
            p = None
        local = self.local_usd_per_busy_s(p) * busy if p else 0.0
        energy = self.energy_j(p, busy) if p else res.energy_j
        return {"cloud_usd": res.cloud_usd, "local_usd": local, "energy_j": energy}

    def teacher_usd(self, minutes: float) -> float:
        return minutes * self._v(self.cfg["teacher_wage_usd_per_min"])
