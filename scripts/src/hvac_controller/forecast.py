"""Open-Meteo hourly forecast: parsed and validated at the boundary, fetched off the tick, cached
on disk, and turned into the 24-hour Outlook the policy reads.

The fetch runs on a single worker thread of its own; a tick only looks at the last result, so a
slow or dead Open-Meteo never delays a decision. A forecast older than MAX_AGE_H, or one that no
longer covers the next HORIZON_H, is dropped and the outlook falls back to the last 24 hours of
outdoor temperature with no sun.
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Mapping, Optional
from zoneinfo import ZoneInfo

from .types import HourAhead, Outlook

API = "https://api.open-meteo.com/v1/forecast"
FIELDS = ("temperature_2m", "shortwave_radiation", "direct_radiation")
UNITS = {"temperature_2m": "°F", "shortwave_radiation": "W/m²", "direct_radiation": "W/m²"}
PLAUSIBLE = {"temperature_2m": (-60.0, 130.0), "shortwave_radiation": (0.0, 1500.0),
             "direct_radiation": (0.0, 1500.0)}
HORIZON_H = 24
MAX_AGE_H = 3.0
REFRESH_H = 1.0
RETRY_MIN = 10.0
TIMEOUT_S = 20.0

Fetch = Callable[[str, float], dict]


class ForecastError(ValueError):
    pass


@dataclass(frozen=True)
class Hour:
    t: datetime          # local, naive
    temp_f: float
    sun_wm2: float       # shortwave (global horizontal), mean over the hour ending at t
    direct_wm2: float


@dataclass(frozen=True)
class Forecast:
    fetched: datetime    # local, naive
    hours: tuple[Hour, ...]


def url(lat: float, lon: float) -> str:
    return API + "?" + urllib.parse.urlencode({
        "latitude": lat, "longitude": lon, "hourly": ",".join(FIELDS), "temperature_unit": "fahrenheit",
        "timezone": "GMT", "forecast_days": 3})


def parse(payload: object, fetched: datetime, tz: ZoneInfo) -> Forecast:
    """UTC hourly rows, Fahrenheit and W/m², consecutive hours. The forecast ends at the first
    missing or implausible value."""
    if not isinstance(payload, dict) or not isinstance(payload.get("hourly"), dict):
        raise ForecastError("no hourly block")
    if payload.get("utc_offset_seconds") != 0:
        raise ForecastError(f"times are not UTC: offset {payload.get('utc_offset_seconds')}")
    units, hourly = payload.get("hourly_units") or {}, payload["hourly"]
    for f, u in UNITS.items():
        if units.get(f) != u:
            raise ForecastError(f"{f} in {units.get(f)!r}, want {u}")
    times = hourly.get("time")
    if not isinstance(times, list) or not times:
        raise ForecastError("no hourly times")
    cols = [hourly.get(f) for f in FIELDS]
    if any(not isinstance(c, list) or len(c) != len(times) for c in cols):
        raise ForecastError("hourly columns differ in length")
    hours, prev = [], None
    for i, stamp in enumerate(times):
        try:
            t = datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            raise ForecastError(f"bad time {stamp!r}")
        if prev is not None and t - prev != timedelta(hours=1):
            raise ForecastError(f"hours not consecutive at {stamp}")
        prev = t
        row = [c[i] for c in cols]
        if not all(isinstance(v, (int, float)) and lo <= v <= hi
                   for v, (lo, hi) in zip(row, (PLAUSIBLE[f] for f in FIELDS))):
            break
        hours.append(Hour(t.astimezone(tz).replace(tzinfo=None), float(row[0]), float(row[1]), float(row[2])))
    if not hours:
        raise ForecastError("no usable hour")
    return Forecast(fetched, tuple(hours))


def stale(fc: Optional[Forecast], now: datetime) -> Optional[str]:
    """Why this forecast can't be used now, or None."""
    if fc is None:
        return "no forecast"
    age = (now - fc.fetched).total_seconds() / 3600
    if age > MAX_AGE_H:
        return f"forecast {age:.1f} h old"
    if fc.hours[0].t > now or fc.hours[-1].t < now + timedelta(hours=HORIZON_H):
        return f"forecast covers {fc.hours[0].t:%m-%d %H:%M}..{fc.hours[-1].t:%m-%d %H:%M} only"
    return None


def outlook(fc: Optional[Forecast], now: datetime, history: Mapping[str, float]) -> Outlook:
    """The next HORIZON_H hours on the hour. `history` is local hour iso -> outdoor F."""
    top = now.replace(minute=0, second=0, microsecond=0)
    ahead = [top + timedelta(hours=h + 1) for h in range(HORIZON_H)]
    why = stale(fc, now)
    if why is None:
        by_t = {h.t: h for h in fc.hours}
        rows = tuple(HourAhead(t, by_t[t].temp_f, by_t[t].sun_wm2) if t in by_t else HourAhead(t, None, 0.0)
                     for t in ahead)
        age = (now - fc.fetched).total_seconds() / 3600
        return Outlook("forecast", f"Open-Meteo, {age:.1f} h old", rows)
    latest = history[max(history)] if history else None
    rows = tuple(HourAhead(t, history.get(hour_key(t - timedelta(hours=24)), latest), 0.0) for t in ahead)
    return Outlook("no_forecast", f"{why}: last 24 h of outdoor repeated, no sun", rows)


def hour_key(t: datetime) -> str:
    return t.replace(minute=0, second=0, microsecond=0).isoformat(timespec="minutes")


def http_fetch(u: str, timeout: float) -> dict:
    with urllib.request.urlopen(u, timeout=timeout) as resp:
        return json.loads(resp.read())


class OpenMeteo:
    """Hourly refresh on its own worker, a bounded timeout, and a disk cache that survives restarts.
    `poll` never blocks: it collects a finished fetch and starts the next one when due."""

    def __init__(self, cache_path: str, lat: float, lon: float, tz: ZoneInfo, fetch: Fetch = http_fetch,
                 pool: Optional[Executor] = None, timeout: float = TIMEOUT_S, log: Callable[[str], None] = print):
        self._path, self._url, self._tz, self._fetch, self._timeout = cache_path, url(lat, lon), tz, fetch, timeout
        self._pool = pool or ThreadPoolExecutor(max_workers=1, thread_name_prefix="hvac-ctl-forecast")
        self._log = log
        self._job: Optional[Future] = None
        self._tried: Optional[datetime] = None
        self.error: Optional[str] = None
        self.current: Optional[Forecast] = self._load()

    def poll(self, now: datetime) -> Optional[Forecast]:
        if self._job is not None and self._job.done():
            job, self._job = self._job, None
            try:
                payload, fetched = job.result()
                self.current, self.error = parse(payload, fetched, self._tz), None
                self._save(payload, fetched)
            except Exception as e:  # kept as status; the outlook degrades on its own when this ages out
                err = f"{type(e).__name__}: {e}"
                if err != self.error:
                    self._log(f"forecast fetch failed: {err}")
                self.error = err
        if self._job is None and self._due(now):
            self._tried = now
            self._job = self._pool.submit(self._get, now)
            return self.poll(now) if self._job.done() else self.current
        return self.current

    def _due(self, now: datetime) -> bool:
        if self._tried is None:
            return True
        since = (now - self._tried).total_seconds() / 3600
        fresh = self.current is not None and (now - self.current.fetched).total_seconds() / 3600 < REFRESH_H
        return not fresh and (self.error is None or since >= RETRY_MIN / 60)

    def _get(self, now: datetime):
        return self._fetch(self._url, self._timeout), now

    def _load(self) -> Optional[Forecast]:
        try:
            with open(self._path) as f:
                raw = json.load(f)
            return parse(raw["payload"], datetime.fromisoformat(raw["fetched"]), self._tz)
        except FileNotFoundError:
            return None
        except (ValueError, TypeError, KeyError) as e:
            self.error = f"cache unreadable: {e!r}"
            return None

    def _save(self, payload: dict, fetched: datetime) -> None:
        tmp = self._path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"fetched": fetched.isoformat(timespec="seconds"), "payload": payload}, f)
        os.replace(tmp, self._path)
