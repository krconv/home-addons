"""Cost per delivered MMBTU per source, the only economic quantity. Pure."""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Mapping, Optional

from .site import Economics, Tariff
from .types import Outlook, Prices, TouBand

Source = Literal["HP", "RADIANT"]
KWH_PER_MMBTU = 293.07


def table(prices: Prices, econ: Economics) -> dict[TouBand, dict[Source, float]]:
    """$/MMBTU delivered, for each band with a known electric rate. Propane carries the boiler's
    own electricity at the same band's rate."""
    propane = prices.propane_gal * 1e6 / (econ.propane_btu_gal * econ.boiler_eff)
    return {band: {"HP": round(rate * KWH_PER_MMBTU / econ.cop, 2),
                   "RADIANT": round(propane + rate * econ.boiler_kwh_mmbtu, 2)}
            for band, rate in prices.kwh.items()}


def choose(costs: Optional[Mapping[Source, float]], running: Source, margin: float) -> tuple[Source, str]:
    """The cheaper source, except that the running one keeps a near-tie: the other must be cheaper
    by `margin`. No costs means no economic switching."""
    if costs is None:
        return running, f"no electric rate: no economic switching, {running} keeps it"
    other: Source = "RADIANT" if running == "HP" else "HP"
    vs = f"{other} ${costs[other]:.0f} vs {running} ${costs[running]:.0f}/MMBTU"
    if costs[other] < costs[running] * (1 - margin):
        return other, vs
    return running, f"{vs}: {running} keeps it"


def scheduled(t: datetime, tariff: Tariff) -> TouBand:
    if t.weekday() >= 5:
        return "Off-peak"
    if tariff.peak_start_h <= t.hour < tariff.peak_end_h:
        return "On-peak"
    return "Mid-peak" if tariff.mid_start_h <= t.hour < tariff.peak_start_h else "Off-peak"


def band_ahead(t: datetime, now: datetime, tou: Optional[TouBand], tariff: Tariff) -> TouBand:
    """The schedule, except that a weekday whose sensor reads Off-peak in scheduled peak hours is a
    holiday for the rest of the day. Later days can't know their holidays."""
    holiday = tou == "Off-peak" and scheduled(now, tariff) != "Off-peak"
    return "Off-peak" if holiday and t.date() == now.date() else scheduled(t, tariff)


def hourly(prices: Prices, econ: Economics, outlook: Outlook, now: datetime, tou: Optional[TouBand],
           tariff: Tariff) -> list[dict]:
    """The next 24 hours: projected band, $/MMBTU per source (None without that band's rate), and
    the outlook's temperature and sun."""
    costs = table(prices, econ)
    rows = []
    for h in outlook.hours:
        band = band_ahead(h.t, now, tou, tariff)
        c = costs.get(band, {})
        rows.append({"t": h.t.strftime("%a %H:00"), "band": band, "HP": c.get("HP"), "RADIANT": c.get("RADIANT"),
                     "temp_f": None if h.temp_f is None else round(h.temp_f, 1), "sun_wm2": round(h.sun_wm2)})
    return rows
