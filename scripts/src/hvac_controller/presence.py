"""Who is home, as a pure state machine over PresenceObs and the presence part of Mem.

Heat is for people, so the doubt goes one way: any person home, any person unknown, or CO2 rising
in the Airthings room means home. Away needs every person credibly away for `away_after_min`
continuous minutes. Low or flat CO2 proves nothing (the pets breathe too).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from .site import Occupancy
from .types import Presence, PresenceObs

PERSON_HOME = "presence.person_home"
UNKNOWN = "presence.unknown_counts_home"
CO2_RISING = "presence.co2_rising"
PENDING = "presence.away_pending"
AWAY = "presence.away"


def decide(obs: PresenceObs, now: datetime, mem: dict, cfg: Occupancy) -> tuple[Presence, dict, dict]:
    """(the decision, the next presence Mem, evidence for status and the journal)."""
    samples, co2_why = _co2_samples(obs, now, mem, cfg)
    slope = _slope(samples, cfg)
    home = [p for p, s in obs.persons.items() if s == "home"]
    unknown = [p for p, s in obs.persons.items() if s is None]
    since: Optional[str] = mem.get("away_since")
    if home:
        rule, why, since = PERSON_HOME, f"{', '.join(home)} home", None
    elif unknown or not obs.persons:
        rule, why, since = UNKNOWN, f"{', '.join(unknown) or 'no person entity'} unknown: counts as home", None
    elif slope is not None and slope >= cfg.co2_rise_ppm_h:
        rule, why, since = CO2_RISING, f"everyone away but CO2 rising {slope:.0f} ppm/h in {obs.co2_room}", None
    else:
        since = since or now.isoformat(timespec="seconds")
        gone = (now - datetime.fromisoformat(since)).total_seconds() / 60
        if gone < cfg.away_after_min:
            rule, why = PENDING, f"everyone away {gone:.0f} of {cfg.away_after_min:.0f} min"
        else:
            rule, why = AWAY, f"everyone away since {since[11:16]}"
    away = rule == AWAY
    ret = obs.return_at if away and obs.return_at and obs.return_at > now else None
    if away and ret:
        why += f"; back {ret:%a %H:%M}"
    if slope is None and co2_why == "ok":
        co2_why = "collecting"
    evidence = {"persons": {p: s or "unknown" for p, s in obs.persons.items()},
                "co2": {"ppm": obs.co2_ppm, "room": obs.co2_room, "erv": obs.erv_mode,
                        "slope_ppm_h": None if slope is None else round(slope, 1), "slope": co2_why}}
    nxt = {"away_since": since, "co2": samples, "co2_key": [obs.co2_room, obs.erv_mode], "rule": rule}
    return Presence(away, rule, why, ret), nxt, evidence


def _co2_samples(obs: PresenceObs, now: datetime, mem: dict, cfg: Occupancy) -> tuple[list, str]:
    """The window's samples, restarted whenever they stop meaning one room under one airflow."""
    if obs.co2_ppm is None:
        return [], "no fresh CO2"
    if mem.get("co2_key") not in (None, [obs.co2_room, obs.erv_mode]):
        old = mem["co2_key"]
        moved = "Airthings moved" if old[0] != obs.co2_room else "ERV mode changed"
        return [[now.isoformat(timespec="seconds"), obs.co2_ppm]], f"{moved}: restarted"
    cut = now - timedelta(minutes=cfg.co2_window_min)
    kept = [s for s in mem.get("co2", []) if datetime.fromisoformat(s[0]) >= cut]
    return kept + [[now.isoformat(timespec="seconds"), obs.co2_ppm]], "ok"


def _slope(samples: list, cfg: Occupancy) -> Optional[float]:
    """Least-squares ppm per hour, or None until the samples span co2_min_span_min."""
    if len(samples) < 4:
        return None
    t0 = datetime.fromisoformat(samples[0][0])
    xs = [(datetime.fromisoformat(t) - t0).total_seconds() / 3600 for t, _ in samples]
    if xs[-1] * 60 < cfg.co2_min_span_min:
        return None
    ys = [v for _, v in samples]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs)
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den if den else None
