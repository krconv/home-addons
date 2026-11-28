import json
import random
from dataclasses import replace
from datetime import datetime, timedelta

from src.hvac_controller import control, cost, presence
from src.hvac_controller.forecast import Forecast, Hour, hour_key
from src.hvac_controller.site import SITE
from src.hvac_controller.types import (CIRCUITS, FLOOR_F, SERVES, ZONES, Blind, Mem, Policy, PresenceObs, Prices,
                                       Reading, Rule)
from tests.hvac_controller.test_core import PRICES, reading, snap

K, M = SITE.persons
HOME = PresenceObs({K: "home", M: "home"})
AWAY = PresenceObs({K: "not_home", M: "not_home"})


def fc(fetched: datetime, temp=40.0, sun=lambda t: 0.0) -> Forecast:
    start = fetched.replace(minute=0) - timedelta(hours=1)
    return Forecast(fetched, tuple(Hour(start + timedelta(hours=h), temp(start + timedelta(hours=h)) if callable(temp)
                                        else temp, sun(start + timedelta(hours=h)), 0.0) for h in range(40)))


def run(s, mem=Mem(), **kw):
    return control.step(s, mem, SITE, dry_run=True, **kw)


def test_a_cold_night_ahead_starts_the_morning_recovery_earlier():
    t = datetime(2026, 12, 1, 3, 40)    # 1 h 50 min before 05:30; the policy's own lead is 1.5 h
    s = snap(now=t, tou="Off-peak", temps={z: reading(66.5) for z in ZONES})
    s = replace(s, presence=HOME)
    mild = run(s, fc=fc(t, temp=38.0))
    assert not mild.wants["HP"].on and mild.status[1]["outlook"]["lead_extra_h"] == 0
    cold = run(s, fc=fc(t, temp=10.0))
    assert cold.wants["HP"].on and cold.wants["HP"].rule is Rule.CALL and "68.3" in cold.wants["HP"].why
    assert cold.status[1]["outlook"]["lead_extra_h"] == 1.25 and cold.status[1]["outlook"]["low_f"] == 10.0
    assert cold.status[1]["policy"]["recover_h"] == 2.75
    capped = run(s, fc=fc(t, temp=-40.0))
    assert capped.status[1]["outlook"]["lead_extra_h"] == SITE.anticipation.lead_max_h


def test_no_forecast_repeats_yesterday_and_still_leads_on_a_cold_one():
    t = datetime(2026, 12, 1, 3, 40)
    mem = Mem(outdoor={hour_key(t - timedelta(hours=h)): 8.0 for h in range(26)})
    s = replace(snap(now=t, tou="Off-peak", temps={z: reading(66.5) for z in ZONES}), presence=HOME)
    stale = fc(t - timedelta(hours=4), sun=lambda h: 600.0)
    out = run(s, mem, fc=stale)
    o = out.status[1]["outlook"]
    assert o["source"] == "no_forecast" and "4.0 h old" in o["why"] and o["sun_ahead"] is None
    assert o["low_f"] == 8.0 and out.wants["HP"].on
    assert [e["source"] for e in out.events if e["kind"] == "forecast"] == ["no_forecast"]
    assert not [e for e in run(s, out.mem, fc=stale).events if e["kind"] == "forecast"]


def test_sun_ahead_skips_a_small_radiant_start_but_not_a_large_one_or_the_floor():
    t = datetime(2026, 12, 1, 8, 0)
    sunny = fc(t, sun=lambda h: 450.0 if 10 <= h.hour <= 14 else 0.0)
    # Backup target is 68.3 - 2 = 66.3; FIRST 65.8 is 0.5 under it.
    s = replace(snap(now=t, temps={"FIRST": reading(65.8, coldest=65.5), "EAST": reading(69), "WEST": reading(69)}),
                presence=HOME)
    assert run(s).wants["RAD_FIRST"].rule is Rule.BACKUP
    held = run(s, fc=sunny)
    assert held.wants["RAD_FIRST"].rule is Rule.SUN_AHEAD and not held.wants["RAD_FIRST"].on
    assert "sun" in held.wants["RAD_FIRST"].why and held.status[1]["outlook"]["sun_ahead"]
    far = replace(s, temps={**s.temps, "FIRST": reading(64.9, coldest=65.5)})
    assert run(far, fc=sunny).wants["RAD_FIRST"].rule is Rule.BACKUP
    cold = replace(s, temps={**s.temps, "FIRST": reading(65.8, coldest=64.9)})
    assert run(cold, fc=sunny).wants["RAD_FIRST"].rule is Rule.FLOOR


def _away_mem(t):
    return Mem(presence={"away_since": (t - timedelta(hours=2)).isoformat(timespec="seconds"), "rule": presence.AWAY})


def test_away_sets_back_to_the_away_band_and_prewarms_only_for_a_return_time():
    t = datetime(2026, 12, 1, 13, 0)
    s = replace(snap(now=t, temps={z: reading(66.5) for z in ZONES}), presence=AWAY)
    home = run(replace(s, presence=HOME))
    assert home.wants["HP"].on and home.status[1]["band"] == {"lo": 68.0, "hi": 70.0}
    away = run(s, _away_mem(t))
    assert not away.wants["HP"].on and away.status[1]["band"] == {"lo": 65.0, "hi": 67.0}
    p = away.status[1]["presence"]
    assert p["state"] == "away" and p["rule"] == presence.AWAY and p["away_band"]["default"]
    assert p["persons"] == {K: "not_home", M: "not_home"}
    later = replace(s, presence=replace(AWAY, return_at=t + timedelta(hours=3)))
    assert not run(later, _away_mem(t)).wants["HP"].on
    soon = replace(s, presence=replace(AWAY, return_at=t + timedelta(hours=1, minutes=20)))
    warm = run(soon, _away_mem(t))
    assert warm.wants["HP"].on and "68.3" in warm.wants["HP"].why and warm.status[1]["band"]["lo"] == 65.0


def test_hourly_cost_projects_bands_and_holidays():
    out = control.context(snap(now=datetime(2026, 12, 4, 10, 0)), Mem(), SITE, None, [])
    rows = cost.hourly(PRICES, SITE.economics, out.outlook, datetime(2026, 12, 4, 10, 0), "Mid-peak", SITE.tariff)
    assert [r["band"] for r in rows[:6]] == ["Mid-peak"] * 4 + ["On-peak"] * 2   # Fri 11:00..16:00
    assert rows[-1]["t"] == "Sat 10:00" and rows[-1]["band"] == "Off-peak"
    assert rows[4]["HP"] == cost.table(PRICES, SITE.economics)["On-peak"]["HP"] == 48.2
    holiday = cost.hourly(PRICES, SITE.economics, out.outlook, datetime(2026, 12, 4, 10, 0), "Off-peak", SITE.tariff)
    assert {r["band"] for r in holiday[:13]} == {"Off-peak"}
    no_rates = cost.hourly(Prices({}, 3.83, True), SITE.economics, out.outlook, datetime(2026, 12, 4, 10), None,
                           SITE.tariff)
    assert no_rates[0]["HP"] is None and no_rates[0]["band"] == "Mid-peak"


def test_forecast_and_presence_never_take_a_band_under_the_floor_or_quiet_the_floor_guard():
    rnd = random.Random(3)
    mem, seen = Mem(), set()
    t = datetime(2026, 12, 1, 0, 0)
    for i in range(1500):
        t += timedelta(minutes=rnd.choice((1, 7, 16, 45)))
        persons = {K: rnd.choice(("home", "not_home", None)), M: rnd.choice(("not_home", "not_home", None))}
        obs = PresenceObs(persons, rnd.choice((None, 400.0 + i, 900.0 - i / 3)), rnd.choice(("Nook", "Main bedroom")),
                          rnd.choice(("Medium", "Off")), rnd.choice((None, t + timedelta(hours=rnd.uniform(0, 5)))))
        temps = {z: rnd.choice((reading(v := rnd.uniform(62, 72), v - rnd.uniform(0, 3)), Blind("x")))
                 for z in ZONES}
        weather = rnd.choice((None, fc(t, temp=rnd.uniform(-30, 60), sun=lambda h: rnd.uniform(0, 900)),
                              fc(t - timedelta(hours=5))))
        policy = rnd.choice((Policy(), Policy(recover_h=0.0, radiant_lead_h=0.0, basement_recover_h=0.0)))
        s = replace(snap(now=t, temps=temps, tou=cost.scheduled(t, SITE.tariff)), presence=obs)
        out = control.step(s, mem, SITE, dry_run=True, policy=policy, fc=weather)
        mem = out.mem
        band = out.status[1]["band"]
        assert band["lo"] >= FLOOR_F + 1 and band["hi"] >= band["lo"] + 1
        for c in CIRCUITS:
            cold = [z for z in SERVES[c] if isinstance(temps[z], Reading) and temps[z].coldest <= FLOOR_F + 1]
            if cold:
                assert out.wants[c].on and out.wants[c].rule is Rule.FLOOR, (t, c, out.wants[c])
        json.dumps(out.status[1])
        st = out.status[1]
        seen.add((st["presence"]["state"], st["outlook"]["source"], bool(st["outlook"]["sun_ahead"])))
    assert len(seen) >= 5, seen


def test_a_return_inside_on_peak_brings_comfort_at_the_peak_start():
    t = datetime(2026, 12, 1, 13, 40)    # Tuesday; On-peak 15-20
    s = replace(snap(now=t, temps={z: reading(67.5) for z in ZONES}),
                presence=replace(AWAY, return_at=t.replace(hour=17, minute=0)))
    out = run(s, _away_mem(t))
    p = out.status[1]["presence"]
    assert p["return_at"] == "2026-12-01T15:00" and "before On-peak" in p["why"]
    assert out.wants["HP"].on and "68.3" in out.wants["HP"].why    # recovery aims at 15:00, not 17:00
    late = replace(s, now=t.replace(hour=15, minute=30))
    assert run(late, _away_mem(t)).status[1]["band"]["lo"] == 68.0
    evening = replace(s, presence=replace(AWAY, return_at=t.replace(hour=21, minute=0)))
    assert run(evening, _away_mem(t)).status[1]["presence"]["return_at"] == "2026-12-01T21:00"


def test_the_away_band_hi_stop_does_not_block_a_prewarm():
    t = datetime(2026, 12, 1, 10, 0)
    # WEST at 68.2 is over the away band's hi stop (67 + 1), EAST is under the comfort target.
    temps = {"EAST": reading(67.5), "WEST": reading(68.2), "FIRST": reading(68.5), "BASEMENT": reading(68.5)}
    s = replace(snap(now=t, temps=temps), presence=replace(AWAY, return_at=t + timedelta(hours=1)))
    assert run(s, _away_mem(t)).wants["HP"].rule is Rule.CALL
    no_return = replace(s, presence=AWAY)
    assert run(no_return, _away_mem(t)).wants["HP"].rule is not Rule.CALL


def test_the_thermometer_overrides_a_warm_forecast_for_the_low():
    t = datetime(2026, 12, 1, 3, 40)
    s = replace(snap(now=t, tou="Off-peak"), presence=HOME, outdoor_f=5.0)
    assert run(s, fc=fc(t, temp=40.0)).status[1]["outlook"]["low_f"] == 5.0
