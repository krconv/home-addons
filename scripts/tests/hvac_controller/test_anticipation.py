import json
import random
from dataclasses import replace
from datetime import datetime, timedelta

from src.hvac_controller import control, cost
from src.hvac_controller.forecast import Forecast, Hour, hour_key
from src.hvac_controller.site import SITE
from src.hvac_controller.types import (CIRCUITS, FLOOR_F, SERVES, ZONES, Blind, Mem, Policy, PresenceObs, Prices,
                                       Reading, Rule)
from tests.hvac_controller.test_core import PRICES, reading, snap

K, M = SITE.persons
HOME = PresenceObs({K: "home", M: "home"})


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
    assert o["source"] == "no_forecast" and "4.0 h old" in o["why"]
    assert o["low_f"] == 8.0 and out.wants["HP"].on
    assert [e["source"] for e in out.events if e["kind"] == "forecast"] == ["no_forecast"]
    assert not [e for e in run(s, out.mem, fc=stale).events if e["kind"] == "forecast"]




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
        policy = rnd.choice((Policy(), Policy(recover_h=0.0)))
        s = replace(snap(now=t, temps=temps, tou=cost.scheduled(t, SITE.tariff)), presence=obs)
        out = control.step(s, mem, SITE, dry_run=True, policy=policy, fc=weather)
        mem = out.mem
        band = out.status[1]["band"]
        assert band["lo"] >= FLOOR_F + 1 and band["hi"] >= band["lo"] + 1
        for c in CIRCUITS:
            cold = [z for z in SERVES[c] if isinstance(temps[z], Reading) and temps[z].coldest <= FLOOR_F + 1
                    and (c == "HP" or out.mem.backup.get(z, {"on": True})["on"])]
            if cold:
                assert out.wants[c].on and out.wants[c].rule is Rule.FLOOR, (t, c, out.wants[c])
        json.dumps(out.status[1])
        st = out.status[1]
        seen.add((st["presence"]["state"], st["outlook"]["source"]))
    assert len(seen) == 4, seen






def test_the_thermometer_overrides_a_warm_forecast_for_the_low():
    t = datetime(2026, 12, 1, 3, 40)
    s = replace(snap(now=t, tou="Off-peak"), presence=HOME, outdoor_f=5.0)
    assert run(s, fc=fc(t, temp=40.0)).status[1]["outlook"]["low_f"] == 5.0
