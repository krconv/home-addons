"""Rebuild open_meteo.json: an Open-Meteo response in the shape forecast.url asks for (UTC, °F,
hourly temperature_2m, shortwave_radiation, direct_radiation), cut from the lab's cached pull
(no network).

  python -m tests.hvac_controller.fixtures.build_open_meteo /workspace/ha/lab/data/real/open_meteo.json 2026-11-19T00:00

The lab pull is local time and has no hourly direct_radiation; direct is shortwave minus the
hour's mean 15-minute diffuse over the hour ending at the stamp, as Open-Meteo defines both.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

OUT = os.path.join(os.path.dirname(__file__), "open_meteo.json")
TZ = ZoneInfo("America/New_York")
HOURS = 48


def build(path: str, start_local: str) -> dict:
    src = json.load(open(path))
    h, m = src["hourly"], src["minutely_15"]
    diffuse = dict(zip(m["time"], m["diffuse_radiation"]))
    t0 = datetime.fromisoformat(start_local)
    i0 = h["time"].index(t0.isoformat(timespec="minutes"))
    rows = {"time": [], "temperature_2m": [], "shortwave_radiation": [], "direct_radiation": []}
    for i in range(i0, i0 + HOURS):
        local = datetime.fromisoformat(h["time"][i])
        quarter = [diffuse.get((local - timedelta(minutes=q)).isoformat(timespec="minutes")) for q in (0, 15, 30, 45)]
        dif = sum(v for v in quarter if v is not None) / max(1, sum(v is not None for v in quarter))
        sw = h["shortwave_radiation"][i]
        rows["time"].append(local.replace(tzinfo=TZ).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M"))
        rows["temperature_2m"].append(h["temperature_2m"][i])
        rows["shortwave_radiation"].append(sw)
        rows["direct_radiation"].append(round(max(0.0, sw - dif), 1))
    return {"latitude": src["latitude"], "longitude": src["longitude"], "generationtime_ms": 0.5,
            "utc_offset_seconds": 0, "timezone": "GMT", "timezone_abbreviation": "GMT", "elevation": src["elevation"],
            "hourly_units": {"time": "iso8601", "temperature_2m": "°F", "shortwave_radiation": "W/m²",
                             "direct_radiation": "W/m²"},
            "hourly": rows}


if __name__ == "__main__":
    with open(OUT, "w") as f:
        json.dump(build(sys.argv[1], sys.argv[2]), f, ensure_ascii=False)
        f.write("\n")
