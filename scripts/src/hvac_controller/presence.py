"""Who is home, as a pure state machine over PresenceObs and the presence part of Mem, and
whether an absence is a trip.

Heat is for people, so the doubt goes one way: any person home, any person unknown, or CO2 rising
in the Airthings room means home. Away needs every person credibly away for `away_after_min`
continuous minutes. Low or flat CO2 proves nothing (the pets breathe too).
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Optional

from .site import Occupancy
from .types import Presence, PresenceObs

PERSON_HOME = "presence.person_home"
UNKNOWN = "presence.unknown_counts_home"
CO2_RISING = "presence.co2_rising"
PENDING = "presence.away_pending"
AWAY = "presence.away"
TRIP = "presence.trip"
TRIP_END = "presence.trip_end"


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


def returning(obs: PresenceObs, now: datetime, tess: Optional[list], cfg: Occupancy) -> tuple[Optional[str], list]:
    """(why a return is under way or None, the car's [last distance, closing in] for next tick).

    The car's ETA counts only while its distance from home is falling, since navigation may be to
    anywhere. The distance sensors report on change, so the direction of the last move stands
    until the car moves again."""
    km, closing = tess or [None, False]
    if obs.tess_km is not None and (km is None or abs(obs.tess_km - km) >= cfg.tess_move_km):
        closing, km = km is not None and obs.tess_km < km, obs.tess_km
    eta_h = None if obs.tess_eta is None else (obs.tess_eta - now).total_seconds() / 3600
    if closing and eta_h is not None and 0 <= eta_h < cfg.eta_within_h:
        why = f"Tess due {obs.tess_eta:%H:%M}, {km:.0f} km out and closing"
    elif obs.nearest_dir == "towards" and obs.nearest_km is not None and obs.nearest_km < cfg.towards_within_km:
        why = f"heading home, {obs.nearest_km:.0f} km out"
    else:
        why = None
    return why, [km, closing]


def trip(p: Presence, back: Optional[str], now: datetime, mem: dict, on_peak: bool, lead_h: float,
         cfg: Occupancy, window: tuple[time, time], day_end: time) -> tuple[Optional[str], dict, Optional[str]]:
    """(trip since or None, the next trip Mem, why it started or ended this tick).

    Decided once a morning, at the first tick inside `window`: still away, nobody on the way back
    and no return within trip_return_beyond_h means hold the away band through the day. A trip ends
    at once when anyone is home; a return time's lead or a return under way ends it only outside
    On-peak, so a trip never starts its recovery at the peak rate."""
    since, decided, today = mem.get("since"), mem.get("decided"), now.date().isoformat()
    why = None
    if since:
        due = _comfort_from(p.return_at, window[1], day_end) if p.return_at else None
        lead_at = due - timedelta(hours=lead_h) if due else None
        if not p.away:
            since, why = None, f"{p.why}: home rules"
        elif on_peak:
            pass
        elif back:
            since, why = None, f"return under way: {back}"
        elif lead_at is not None and now >= lead_at:
            since, why = None, f"recover for {p.return_at:%a %H:%M} from {lead_at:%H:%M}"
    elif window[0] <= now.time() < window[1] and decided != today:
        decided = today
        far = p.return_at is None or p.return_at - now > timedelta(hours=cfg.trip_return_beyond_h)
        if p.away and not back and far:
            since = now.isoformat(timespec="seconds")
            why = f"away at {now:%H:%M}, " + (f"back {p.return_at:%a %H:%M}" if p.return_at else "no return time")
    return since, {**mem, "since": since, "decided": decided}, why


def _comfort_from(t: datetime, day_start: time, day_end: time) -> datetime:
    """A return in the night band needs no recovery before the next morning."""
    if day_start <= t.time() < day_end:
        return t
    day = t.date() + timedelta(days=1) if t.time() >= day_end else t.date()
    return datetime.combine(day, day_start, t.tzinfo)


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
