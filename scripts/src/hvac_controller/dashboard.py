"""The status as flat sensors, for native Home Assistant cards. Pure: the status the controller
publishes in, entity id -> (state, attributes) out, every value read from that status."""
from __future__ import annotations

from datetime import datetime
from typing import Mapping, Optional

from .types import CIRCUITS, SERVES

MAX_STATE = 255
DEG = "°F"
NAMES = {"EAST": "East", "WEST": "West", "FIRST": "First", "BASEMENT": "Basement"}
CIRCUIT_NAMES = {"HP": "Heat pump", "RAD_WEST": "West radiant", "RAD_FIRST": "First radiant",
                 "RAD_BASEMENT": "Basement radiant"}
NOTICES = {"floor": "Under the floor", "sensor": "Room sensors dead", "lockout": "Heat pump not heating",
           "boiler": "Radiant heat not arriving"}
SENSORS = {   # key -> (friendly name, icon)
    "heat_pump": ("HVAC heat pump", "mdi:heat-pump"),
    "radiant_west": ("HVAC West radiant", "mdi:heating-coil"),
    "radiant_first": ("HVAC First radiant", "mdi:heating-coil"),
    "radiant_basement": ("HVAC Basement radiant", "mdi:heating-coil"),
    "boiler": ("HVAC boiler", "mdi:water-boiler"),
    "coldest_room": ("HVAC coldest room", "mdi:thermometer-low"),
    "zone_east": ("HVAC East zone", "mdi:home-thermometer"),
    "zone_west": ("HVAC West zone", "mdi:home-thermometer"),
    "zone_first": ("HVAC First zone", "mdi:home-thermometer"),
    "zone_basement": ("HVAC Basement zone", "mdi:home-thermometer"),
    "band": ("HVAC comfort band", "mdi:thermometer-lines"),
    "presence": ("HVAC presence", "mdi:home-account"),
    "erv": ("HVAC ERV", "mdi:air-filter"),
    "notice": ("HVAC notice", "mdi:bell-alert"),
    "decision": ("HVAC decision", "mdi:head-cog"),
}
TEMPERATURE = {"unit_of_measurement": DEG, "device_class": "temperature", "state_class": "measurement"}

Flat = tuple[str, dict]


def sensors(state: str, a: Mapping, prefix: str) -> dict[str, Flat]:
    writing, circuits = a["control"]["writing"], a["circuits"]
    basement = a["settings"]["basement"]["value"]
    flat = {
        "heat_pump": heat_pump(circuits["HP"], a["heat_pump"]["lockout"]["state"], writing),
        "radiant_west": radiant(circuits["RAD_WEST"], writing),
        "radiant_first": radiant(circuits["RAD_FIRST"], writing),
        "radiant_basement": radiant(circuits["RAD_BASEMENT"], writing, basement),
        "boiler": boiler(a["boiler"]),
        "coldest_room": coldest_room(a["zones"], a["floor_guard"]),
        **{f"zone_{z.lower()}": zone(z, t, a) for z, t in a["zones"].items()},
        "band": (f"{a['band']['lo']:g}–{a['band']['hi']:g} {DEG}",
                 {k: a["band"][k] for k in ("lo", "hi", "rule", "why")}),
        "presence": presence(a["presence"]),
        "erv": erv(a["erv"]),
        "notice": notice(a["notify"]),
        "decision": (decision(state, a), {}),
    }
    return {prefix + k: (s[:MAX_STATE], {"friendly_name": SENSORS[k][0], "icon": SENSORS[k][1], **attrs})
            for k, (s, attrs) in flat.items()}


def _circuit(c: Mapping) -> dict:
    return {k: c[k] for k in ("on", "setpoint", "rule", "why")}


def heat_pump(c: Mapping, lockout: str, writing: bool) -> Flat:
    if lockout == "locked":
        s = "Locked out: calling for recovery" if c["on"] else "Off: lockout"
    elif c["on"]:
        s = f"{'Running' if writing else 'Would run'} at {c['setpoint']} {DEG}"
    else:
        s = "Off"
    return s, _circuit(c)


def radiant(c: Mapping, writing: bool, hold_f: Optional[float] = None) -> Flat:
    if c["on"]:
        s = f"{'Calling' if writing else 'Would call'} at {c['setpoint']} {DEG}"
    else:
        s = "Holding" if hold_f is None else f"Holding {hold_f:g} {DEG}"
    return s, _circuit(c)


def boiler(b: Mapping) -> Flat:
    s = {"on": "Firing" if b["burner"] else "Not firing", "off": "Off"}.get(b["power"], "Unavailable")
    return s, {k: b.get(k) for k in ("power", "ch_f", "ch_plan_f", "on_plan")}


def _temp(v: Optional[float]) -> str:
    return "unknown" if v is None else f"{v:.1f}"


def _room(z: str, t: Mapping) -> str:
    return t.get("coldest_room") or f"{NAMES[z]} thermostat"


def coldest_room(zones: Mapping, floor: list) -> Flat:
    seen = {z: t for z, t in zones.items() if "coldest" in t}
    if not seen:
        return "unknown", {**TEMPERATURE, "room": None, "zone": None, "guard": False}
    z = min(seen, key=lambda k: seen[k]["coldest"])
    return _temp(seen[z]["coldest"]), {**TEMPERATURE, "room": _room(z, seen[z]), "zone": NAMES[z],
                                       "guard": z in floor}


def zone(z: str, t: Mapping, a: Mapping) -> Flat:
    attrs = {**TEMPERATURE, "coldest": t.get("coldest"), "coldest_room": t.get("coldest_room"),
             "tier": t.get("tier", "blind"), "summary": summary(z, t, a)}
    return _temp(t.get("temp")), attrs


def summary(z: str, t: Mapping, a: Mapping) -> str:
    if "blind" in t:
        return f"blind: {t['blind']}"
    basement = a["settings"]["basement"]["value"] if z == "BASEMENT" else None
    if z in a["floor_guard"]:
        verdict = "floor guard"
    elif t["tier"] == "thermostat":
        verdict = f"target {basement if basement is not None else a['band']['lo']:g}"
    elif basement is not None:
        verdict = f"under target {basement:g}" if t["temp"] < basement else "at target"
    else:
        lo, hi = a["band"]["lo"], a["band"]["hi"]
        verdict = "under band" if t["temp"] < lo else "over band" if t["temp"] > hi else "in band"
    if t["tier"] == "thermostat":
        return f"thermostat, {verdict}"
    return f"coldest {(t.get('coldest_room') or 'room').lower()} {t['coldest']:.1f}, {verdict}"


def presence(p: Mapping) -> Flat:
    trip, away = p["trip"]["on"], p["state"] == "away"
    s = "Trip" if trip else "Away" if away else "Home"
    since = p["trip"]["since"] if trip else p.get("away_since") if away else None
    return s, {"why": p["why"], "since": since, "returning": p["trip"]["returning"], "return_at": p["return_at"]}


def erv(e: Mapping) -> Flat:
    return e["intended"] or "Unknown", {"actual": e["actual"], "match": e["intended"] == e["actual"],
                                        "agreement": e["agreement"], "rule": e["rule"], "why": e["why"]}


def notice(episodes: Mapping) -> Flat:
    sent = {k: e for k, e in episodes.items() if e.get("sent")}
    if not sent:
        return "None", {"message": None, "at": None, "sent": False}
    key = max(sent, key=lambda k: sent[k]["sent"])
    e, (kind, _, z) = sent[key], key.partition(":")
    what = NOTICES.get(kind, e.get("title") or kind) + (f", {NAMES.get(z, z)}" if z else "")
    return f"{what} {datetime.fromisoformat(e['sent']):%H:%M}", {
        "message": e.get("message"), "at": e["sent"], "sent": bool(e.get("pushed"))}


def decision(state: str, a: Mapping) -> str:
    """One sentence for the phone's first screen: what is heating and why, or why nothing is."""
    if state.startswith("off"):
        return "Off: the controller is standing down"
    if state == "hand-back":
        return "Leaving Live: every thermostat back to its hold"
    writing, circuits = a["control"]["writing"], a["circuits"]
    on = [c for c in CIRCUITS if circuits[c]["on"]]
    if not on:
        if a["floor_guard"]:
            return f"Holding: floor guard on {', '.join(NAMES[z] for z in a['floor_guard'])}"
        if all(not _short(z, t, a) for z, t in a["zones"].items()):
            return "Holding: every room in band"
        return f"Holding: {circuits['HP']['why']}"
    parts = []
    for c in on:
        verb = ("running" if writing else "would run") if c == "HP" else ("calling" if writing else "would call")
        parts.append(f"{CIRCUIT_NAMES[c]} {verb} at {circuits[c]['setpoint']} {DEG}")
    first = circuits[on[0]]
    cold = [z for z in SERVES[on[0]] if z in a["floor_guard"] and "coldest" in a["zones"][z]]
    if first["rule"] == "guard.floor" and cold:
        z = min(cold, key=lambda k: a["zones"][k]["coldest"])
        why = f"floor guard, {NAMES[z]} {a['zones'][z]['coldest']:.1f} {DEG}"
    else:
        why = first["why"]
    return "; ".join([f"{parts[0]}, {why}", *parts[1:]])


def _short(z: str, t: Mapping, a: Mapping) -> bool:
    """A zone under its target: the band's low, or the basement setting."""
    if "temp" not in t:
        return False
    lo = a["settings"]["basement"]["value"] if z == "BASEMENT" else a["band"]["lo"]
    return t["temp"] < lo
