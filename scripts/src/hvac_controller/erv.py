"""The ERV mode the controller would choose, as a first-match rule table. Pure.

Journal only: automation.erv_control stays in charge and the app never writes the ERV. Each tick
also predicts what erv_control does, from its documented logic, so status can tell a policy
difference from drift, and the owner's manual tests (erv_control off) from both.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from .types import ErvObs, Presence, TouBand

CO2_HIGH_PPM = 1200.0     # Maximum above this ...
CO2_RELEASE_PPM = 1000.0  # ... until under this
CO2_LOW_PPM = 800.0       # fresh CO2 under this is low enough for Minimum on-peak
FROST_F = 33.0            # exhaust leaving the core under this is frosting the core
FROST_RELEASE_F = 35.0

FROST = "erv.frost"
CO2_HIGH = "erv.co2_high"
IAQ_UNKNOWN = "erv.iaq_unknown"
RADON = "erv.radon"
AWAY = "erv.away"
PEAK_LOW_CO2 = "erv.peak_low_co2"
OCCUPIED = "erv.occupied"


@dataclass(frozen=True)
class Facts:
    co2: Optional[float]
    co2_high: bool            # after hysteresis
    radon: Optional[bool]
    frost: bool               # after hysteresis
    exhaust_out_f: Optional[float]
    away: bool
    tou: Optional[TouBand]


# First match wins. No row says Off: ventilation never stops on the app's account.
RULES: tuple[tuple[str, str, Callable[[Facts], bool]], ...] = (
    (FROST, "Minimum", lambda f: f.frost),
    (CO2_HIGH, "Maximum", lambda f: f.co2_high),
    (IAQ_UNKNOWN, "Medium", lambda f: f.co2 is None or f.radon is None),
    (RADON, "Medium", lambda f: bool(f.radon)),
    (AWAY, "Minimum", lambda f: f.away),
    (PEAK_LOW_CO2, "Minimum", lambda f: f.tou == "On-peak" and f.co2 is not None and f.co2 < CO2_LOW_PPM),
    (OCCUPIED, "Medium", lambda f: True),
)


@dataclass(frozen=True)
class ErvIntent:
    mode: str
    rule: str
    why: str
    actual: Optional[str]
    automation: Optional[bool]
    would: Optional[str]      # what erv_control does now, by its documented logic
    agreement: str            # agree | policy | test | drift | unknown

    def status(self) -> dict:
        return {"intended": self.mode, "rule": self.rule, "why": self.why, "actual": self.actual,
                "erv_control": {"on": self.automation, "would": self.would,
                                "agrees": None if self.would is None else self.would == self.mode},
                "agreement": self.agreement}


def decide(obs: ErvObs, co2: Optional[float], tou: Optional[TouBand], who: Presence, mem: dict) -> tuple[ErvIntent, dict]:
    """(the intent, the next ERV Mem). Hysteresis lives in Mem; an unknown reading releases it."""
    co2_high = co2 is not None and (co2 > CO2_HIGH_PPM or (bool(mem.get("co2_high")) and co2 >= CO2_RELEASE_PPM))
    t = obs.exhaust_out_f
    frost = t is not None and (t < FROST_F or (bool(mem.get("frost")) and t < FROST_RELEASE_F))
    f = Facts(co2, co2_high, obs.radon_high, frost, t, who.away, tou)
    rule, mode = next((r, m) for r, m, applies in RULES if applies(f))
    would = erv_control(co2, tou)
    intent = ErvIntent(mode, rule, _why(rule, f), obs.mode, obs.automation, would,
                       agreement(mode, obs.mode, obs.automation, would))
    return intent, {**mem, "co2_high": co2_high, "frost": frost}


def erv_control(co2: Optional[float], tou: Optional[TouBand]) -> Optional[str]:
    """automation.erv_control ("Attic Fan CO2 Control") as documented: it is Off on-peak with low
    CO2, which the app's rules never choose. None when its inputs are unknown."""
    if co2 is None or tou is None:
        return None
    if co2 > CO2_HIGH_PPM:
        return "Maximum"
    if tou != "On-peak":
        return "Medium"
    return "Maximum" if co2 > CO2_LOW_PPM else "Off"


def agreement(intended: str, actual: Optional[str], automation: Optional[bool], would: Optional[str]) -> str:
    """agree: the ERV runs what the rules want. test: erv_control is off, so the owner is running
    the ERV by hand. policy: erv_control did its documented thing and the rules differ. drift:
    the ERV shows neither."""
    if actual is None:
        return "unknown"
    if actual == intended:
        return "agree"
    if automation is False:
        return "test"
    if automation is None or would is None:
        return "unknown"
    return "policy" if actual == would else "drift"


def _why(rule: str, f: Facts) -> str:
    co2 = "CO2 unknown" if f.co2 is None else f"CO2 {f.co2:.0f}"
    if rule == FROST:
        extra = "; overrides CO2 high" if f.co2_high else ("; overrides radon" if f.radon else "")
        return f"exhaust out {f.exhaust_out_f:.1f} F under {FROST_RELEASE_F:.0f}{extra}"
    if rule == CO2_HIGH:
        return f"{co2} over {CO2_RELEASE_PPM:.0f} (on at {CO2_HIGH_PPM:.0f})"
    if rule == IAQ_UNKNOWN:
        return co2 if f.co2 is None else "radon flag unknown"
    if rule == RADON:
        return f"radon flag on, {co2}"
    if rule == AWAY:
        return f"away, {co2}"
    if rule == PEAK_LOW_CO2:
        return f"On-peak, {co2} under {CO2_LOW_PPM:.0f}"
    return f"{f.tou or 'band unknown'}, {co2}"
