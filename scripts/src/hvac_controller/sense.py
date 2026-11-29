"""Raw Home Assistant states in, one validated Snapshot out. Pure.

The validation boundary: after `read`, nothing parses a state string or checks "unavailable".
"""
from __future__ import annotations

import math
from datetime import datetime, time, timedelta
from statistics import mean
from typing import Mapping, Optional

from .site import Site
from .types import (CIRCUITS, ZONES, Blind, BoilerObs, ErvObs, HeatPumpObs, PresenceObs, Prices, Reading, Snapshot, Tier,
                    TstatObs, Zone, ZoneTemp)

RawStates = Mapping[str, dict]   # entity_id -> REST state object
MISSING = ("unavailable", "unknown", "", None)
TOU = ("Off-peak", "Mid-peak", "On-peak")
MODES = {"Off": "off", "Dry run": "dry", "Live": "live"}
FEET_PER_KM = 3280.84   # the Proximity integration reports feet


def read(states: RawStates, now: datetime, site: Site) -> Snapshot:
    tstats = {c: thermostat(states.get(site.thermostats[c].entity)) for c in CIRCUITS}
    tou = _state(states.get(site.tou_band))
    return Snapshot(
        now=now,
        mode=MODES.get(_state(states.get(site.mode)), "dry"),
        temps={z: fuse_zone(z, states, now, site, tstats) for z in ZONES},
        tstats=tstats,
        tou=tou if tou in TOU else None,
        hp=heat_pump(states, now, site),
        boiler=boiler(states, now, site),
        prices=prices(states, site),
        outdoor_f=_float(_state(states.get(site.outdoor))),
        presence=presence(states, now, site),
        erv=erv(states, now, site),
        settings={k: v for k, e in site.helpers.items()
                  if (v := _float(_state(states.get(e)))) is not None and math.isfinite(v)},
    )


def erv(states: RawStates, now: datetime, site: Site) -> ErvObs:
    mode = _state(states.get(site.erv_mode))
    return ErvObs(mode=None if mode in MISSING else mode, automation=_on(states.get(site.erv_automation)),
                  radon_high=_on(states.get(site.radon_flag)),
                  exhaust_out_f=numeric_within(states.get(site.erv_exhaust_out), now, site,
                                               site.limits.erv_probe_fresh_min, (-40.0, 100.0)))


def numeric_within(st: Optional[dict], now: datetime, site: Site, max_min: float,
                   plausible: tuple[float, float]) -> Optional[float]:
    v = _fresh_float(st, now, site, max_min)
    return v if v is not None and plausible[0] <= v <= plausible[1] else None


def _on(st: Optional[dict]) -> Optional[bool]:
    return {"on": True, "off": False}.get(_state(st))


def presence(states: RawStates, now: datetime, site: Site) -> PresenceObs:
    persons = {p: None if (s := _state(states.get(p))) in MISSING else ("home" if s == "home" else "not_home")
               for p in site.persons}
    room = _state(states.get(site.airthings_location))
    erv = _state(states.get(site.erv_mode))
    co2 = _fresh_float(states.get(site.co2), now, site, site.limits.co2_fresh_min)
    feet = _float(_state(states.get(site.nearest_distance)))
    way = _state(states.get(site.nearest_direction))
    return PresenceObs(persons, co2 if co2 is not None and co2 > 0 else None,
                       None if room in MISSING else room, None if erv in MISSING else erv,
                       return_at(_state(states.get(site.return_time)), now),
                       tess_eta=_time(_state(states.get(site.tess_eta)), site),
                       tess_km=km_from_home(states.get(site.tess_tracker), site),
                       nearest_km=feet / FEET_PER_KM if feet is not None and feet >= 0 else None,
                       nearest_dir=None if way in MISSING else way)


def km_from_home(st: Optional[dict], site: Site) -> Optional[float]:
    """Great-circle distance from the tracker's GPS fix to zone.home; None without a fix."""
    at = (st or {}).get("attributes") or {}
    lat, lon = _float(at.get("latitude")), _float(at.get("longitude"))
    if _state(st) in MISSING or lat is None or lon is None:
        return None
    (hlat, hlon), r = site.location, math.radians
    a = math.sin(r(lat - hlat) / 2) ** 2 + math.cos(r(lat)) * math.cos(r(hlat)) * math.sin(r(lon - hlon) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def return_at(v, now: datetime) -> Optional[datetime]:
    """An input_datetime with date and time, or time only (its next occurrence); None when unset,
    unparseable or past."""
    if v in MISSING:
        return None
    try:
        if ":" not in v[:10]:
            at = datetime.fromisoformat(v) if len(v) > 10 else None   # date only: no time to aim for
        else:
            at = datetime.combine(now.date(), time.fromisoformat(v))
            at = at if at > now else at + timedelta(days=1)
    except (TypeError, ValueError):
        return None
    return at if at is not None and at.tzinfo is None and at > now else None


def fuse_zone(zone: Zone, states: RawStates, now: datetime, site: Site,
              tstats: Mapping[str, TstatObs]) -> ZoneTemp:
    """Eye-level rooms first; a settled Airthings replaces its room's template (never both).
    With no fresh room, the thermostat's reading minus its offsets; with neither, Blind."""
    lim = site.limits
    cfg = site.zones[zone]
    airthings_room = _settled_airthings_room(states, now, site)
    rooms: dict[str, float] = {}
    for room in cfg.rooms:
        entity = site.airthings_temp if room.name == airthings_room else room.eye_level
        v = numeric(states.get(entity), now, site) if entity else None
        if v is not None:
            rooms[room.name] = v
    if rooms:
        coldest = min(rooms, key=rooms.get)
        return Reading(round(mean(rooms.values()), 2), rooms[coldest], Tier.ROOM, tuple(rooms), coldest)
    t = tstats[cfg.thermostat]
    spec = site.thermostats[cfg.thermostat]
    if t.reading is not None and lim.plausible_f[0] <= t.reading <= lim.plausible_f[1]:
        return Reading(t.reading - spec.offset_f, t.reading - spec.coldest_gap_f, Tier.THERMOSTAT, ())
    return Blind("no fresh room sensor and no thermostat reading")


def _settled_airthings_room(states: RawStates, now: datetime, site: Site) -> Optional[str]:
    loc = states.get(site.airthings_location)
    room = _state(loc)
    since = _time(loc.get("last_changed"), site) if loc else None
    if room in MISSING or since is None:
        return None
    return room if (now - since).total_seconds() >= site.limits.airthings_settle_min * 60 else None


def numeric(st: Optional[dict], now: datetime, site: Site) -> Optional[float]:
    """A plausible, fresh temperature, or None."""
    v = _fresh_float(st, now, site, site.limits.room_max_age_min)
    return v if v is not None and site.limits.plausible_f[0] <= v <= site.limits.plausible_f[1] else None


def heat_pump(states: RawStates, now: datetime, site: Site) -> HeatPumpObs:
    lim = site.limits
    power = _fresh_float(states.get(site.hp_power), now, site, lim.hp_fresh_min)
    on = {"on": True, "off": False}.get(_state(states.get(site.hp_compressor))) if power is not None else None
    return HeatPumpObs(compressor=on, power_w=power if power is not None and power >= 0 else None)


def boiler(states: RawStates, now: datetime, site: Site) -> BoilerObs:
    power = _on(states.get(site.boiler_power))
    return BoilerObs(power=power, ch_f=_float(_state(states.get(site.boiler_ch))) if power else None,
                     burner=_on(states.get(site.boiler_burner)))


def prices(states: RawStates, site: Site) -> Prices:
    """A missing or non-positive helper drops its band (no economic switching there); a missing
    propane helper falls back to the configured price, flagged."""
    kwh = {b: v for b, e in site.rates.items() if (v := _float(_state(states.get(e)))) is not None and v > 0}
    gal = _float(_state(states.get(site.propane_price)))
    if gal is None or gal <= 0:
        return Prices(kwh, site.economics.propane_default_gal, propane_default=True)
    return Prices(kwh, gal, propane_default=False)


def _fresh_float(st: Optional[dict], now: datetime, site: Site, max_min: float) -> Optional[float]:
    v = _float(_state(st))
    return v if v is not None and _is_fresh(st, now, site, max_min) else None


def _is_fresh(st: Optional[dict], now: datetime, site: Site, max_min: float) -> bool:
    """Freshness uses last_reported when present, because last_updated does not move while a
    value is constant."""
    seen = _time(st.get("last_reported") or st.get("last_updated"), site) if st else None
    return seen is not None and (now - seen).total_seconds() <= max_min * 60


def thermostat(st: Optional[dict]) -> TstatObs:
    if _state(st) in MISSING:
        return TstatObs(available=False)
    at = st.get("attributes") or {}
    sp = _float(at.get("temperature"))
    return TstatObs(available=True, mode=st["state"], setpoint=None if sp is None else int(round(sp)),
                    reading=_float(at.get("current_temperature")), action=at.get("hvac_action"))


def _state(st: Optional[dict]):
    return None if st is None else st.get("state")


def _float(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _time(v, site: Site) -> Optional[datetime]:
    try:
        t = datetime.fromisoformat(v)
    except (TypeError, ValueError):
        return None
    return t.astimezone(site.tz).replace(tzinfo=None) if t.tzinfo else t
