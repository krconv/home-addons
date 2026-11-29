"""Notification episodes, as a pure state machine over this tick's conditions.

Four things are worth a phone buzz: a room under the floor for half an hour while the guard
calls for heat (one episode for the whole house; the guard engaging is its job, not news), a
heat pump lockout, radiant heat needed while the boiler can't deliver it, and a zone whose room
sensors have all gone stale. A boiler that is merely off is not one of them. A condition becomes an episode once it holds for
its debounce; an episode notifies at most once and ends only after its condition has been clear
for CLEAR_MIN, so a flapping condition can't notify twice.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Mapping, Optional

from .site import MAX_CALL_F, Site
from .types import RADIANT, Mem, Notice, Reading, Snapshot, Tier

CLEAR_MIN = 30.0
FLOOR_DEBOUNCE_MIN = 30.0


@dataclass(frozen=True)
class Condition:
    key: str
    debounce_min: float
    title: str
    message: str


def conditions(snap: Snapshot, mem: Mem, site: Site) -> list[Condition]:
    """What is wrong right now, before any debounce. Reads the Mem the guards just updated."""
    out = []
    under = [f"{z} {snap.temps[z].coldest:.1f} F" for z in mem.floor
             if isinstance(snap.temps[z], Reading) and snap.temps[z].coldest < site.floor_f]
    if under:
        out.append(Condition("floor", FLOOR_DEBOUNCE_MIN, "House under the floor",
                             f"{', '.join(under)}, under {site.floor_f:.0f} F with the floor guard calling for heat"))
    if mem.lockout.get("state") == "locked":
        lim = site.limits
        out.append(Condition("lockout", max(0.0, lim.lockout_notify_min - lim.lockout_min), "Heat pump not heating",
                             f"East calling with the compressor off since {mem.lockout['since'][11:16]}; radiant carries the house"))
    need = _radiant_need(snap, mem, site)
    b = snap.boiler
    if need and (b.power is not True or b.burner is False):
        what = {True: "no burner", False: "boiler off", None: "boiler unavailable"}[b.power]
        out.append(Condition("boiler", 30.0, "Radiant heat not arriving", f"{need}, {what}"))
    for z, cfg in site.zones.items():
        t = snap.temps[z]
        if any(r.eye_level for r in cfg.rooms) and not (isinstance(t, Reading) and t.tier is Tier.ROOM):
            out.append(Condition(f"sensor:{z}", 0.0, f"{z} room sensors dead",
                                 f"no {z} room sensor in {site.limits.room_max_age_min:.0f} min; "
                                 + ("thermostat reading only" if isinstance(t, Reading) else "zone is blind")))
    return out


def _radiant_need(snap: Snapshot, mem: Mem, site: Site) -> Optional[str]:
    """A radiant thermostat calling at a setpoint the controller or baseline would use (not an
    85 F test relay), or a floor-guard zone radiant is heating: the basement, or a heat-pump zone
    radiant is backing up."""
    calling = [c for c in RADIANT if snap.tstats[c].action == "heating"
               and snap.tstats[c].setpoint is not None and snap.tstats[c].setpoint <= MAX_CALL_F]
    if calling:
        return f"{', '.join(calling)} calling"
    floor = [z for z in mem.floor if mem.backup.get(z, {"on": True})["on"]]
    return f"floor guard on {', '.join(floor)}" if floor else None


def update(conds: list[Condition], now: datetime, mem: Mem, push: bool = False) -> tuple[Notice, ...]:
    """Advance every episode one tick; return the notices that cross their debounce now. An
    episode keeps its notice, and whether it went to the phones (`push`), for the status."""
    live = {c.key: c for c in conds}
    eps, out = dict(mem.notify), []
    iso = now.isoformat(timespec="seconds")
    for key in list(eps):
        e = eps[key]
        if key in live:
            eps[key] = {**e, "clear": None}
        elif not e.get("sent"):
            del eps[key]
        elif e.get("clear") is None:
            eps[key] = {**e, "clear": iso}
        elif now - datetime.fromisoformat(e["clear"]) >= timedelta(minutes=CLEAR_MIN):
            del eps[key]
    for key, c in live.items():
        e = eps.setdefault(key, {"since": iso, "sent": None, "clear": None})
        if not e["sent"] and now - datetime.fromisoformat(e["since"]) >= timedelta(minutes=c.debounce_min):
            e.update(sent=iso, title=c.title, message=c.message, pushed=push)
            out.append(Notice(key, c.title, c.message))
    mem.notify = eps
    return tuple(out)


def recipients(persons: Mapping[str, Optional[str]], phones: Mapping[str, str]) -> list[str]:
    """Whoever is home; everyone when nobody is, or nobody is known to be."""
    home = [phones[p] for p, s in persons.items() if s == "home" and p in phones]
    return home or list(phones.values())
