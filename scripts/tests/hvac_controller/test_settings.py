"""Comfort, floor and away settings from Home Assistant helpers, read every tick."""
from dataclasses import replace
from datetime import timedelta

import pytest

from src.hvac_controller import control, sense
from src.hvac_controller.site import SITE, tuned
from src.hvac_controller.types import FLOOR_F, ZONES, Mem, Rule
from tests.hvac_controller.test_core import DAY, _state, reading, snap

NIGHT = DAY.replace(hour=2)


def test_missing_helpers_keep_the_site_defaults():
    site, shown = tuned(SITE, {})
    assert site.comfort == SITE.comfort and site.occupancy == SITE.occupancy and site.floor_f == FLOOR_F
    assert shown == {
        "floor": {"value": 64.0, "source": "default", "clamped": False},
        "comfort": {"value": 68.0, "source": "default", "clamped": False},
        "night": {"value": 65.0, "source": "default", "clamped": False},
        "basement": {"value": 65.0, "source": "default", "clamped": False},
        "away_lo": {"value": 65.0, "source": "default", "clamped": False},
        "away_hi": {"value": 67.0, "source": "default", "clamped": False},
    }


def test_helpers_replace_the_lows_and_keep_the_day_gap():
    site, shown = tuned(SITE, {"comfort": 69.5, "night": 64, "basement": 66, "away_lo": 66, "away_hi": 68})
    c = site.comfort
    assert (c.day_lo, c.day_hi, c.night_lo, c.basement_f) == (69.5, 71.5, 65.0, 66.0)
    assert shown["night"] == {"value": 65.0, "source": "helper", "clamped": True}
    assert (site.occupancy.away.lo, site.occupancy.away.hi, site.occupancy.away_default) == (66, 68, False)
    assert shown["comfort"]["source"] == "helper" and not shown["comfort"]["clamped"]


def test_a_raised_floor_lifts_every_low_and_the_away_band():
    site, shown = tuned(SITE, {"floor": 67, "away_lo": 65, "away_hi": 66})
    c, away = site.comfort, site.occupancy.away
    assert site.floor_f == 67 and min(c.day_lo, c.night_lo, c.basement_f, c.coast_lo) == 68
    assert (away.lo, away.hi) == (68, 69) and shown["away_hi"]["clamped"]


@pytest.mark.parametrize("raw", [
    {"floor": 60}, {"comfort": 40, "night": 90}, {"away_lo": 70, "away_hi": 60}, {"floor": 72, "comfort": 50},
])
def test_clamping_never_raises_and_bands_stay_valid(raw):
    site, _ = tuned(SITE, raw)
    c = site.comfort
    assert site.floor_f >= FLOOR_F
    assert min(c.day_lo, c.night_lo, c.basement_f, site.occupancy.away.lo) >= site.floor_f + 1
    assert c.day_hi >= max(c.day_lo, c.night_lo) + 1 and site.occupancy.away.hi >= site.occupancy.away.lo + 1
    for hour in (2, 10, 16):
        s = snap(now=DAY.replace(hour=hour), tou="On-peak" if hour == 16 else "Mid-peak",
                 temps={z: reading(66.0) for z in ZONES})
        control.step(replace(s, settings=raw), Mem(), SITE)


def test_sense_reads_finite_helper_values_only():
    st = {"input_number.hvac_comfort_temperature": _state("69.5", DAY),
          "input_number.hvac_night_temperature": _state("unavailable", DAY),
          "input_number.hvac_floor_minimum": _state("nan", DAY),
          "input_number.hvac_away_low": _state("66", DAY - timedelta(days=30))}   # on change: never stale
    assert sense.read(st, DAY, SITE).settings == {"comfort": 69.5, "away_lo": 66.0}
    assert set(SITE.helpers.values()) <= SITE.read_list()


def test_the_effective_floor_moves_the_floor_guard():
    s = snap(now=NIGHT, temps={"FIRST": reading(66.0)})
    assert control.step(s, Mem(), SITE).wants["HP"].rule is not Rule.FLOOR
    raised = control.step(replace(s, settings={"floor": 65.5}), Mem(), SITE)
    assert raised.wants["HP"].rule is Rule.FLOOR and raised.mem.floor == ["FIRST"]
    assert raised.status[1]["settings"]["floor"] == {"value": 65.5, "source": "helper", "clamped": False}


def test_the_comfort_helper_sets_the_band_on_the_next_tick():
    s = snap(temps={z: reading(68.5) for z in ZONES})
    assert control.step(s, Mem(), SITE).status[1]["band"]["lo"] == 68.0
    out = control.step(replace(s, settings={"comfort": 70}), Mem(), SITE)
    assert (out.status[1]["band"]["lo"], out.status[1]["band"]["hi"]) == (70, 72)
    assert out.wants["HP"].on
