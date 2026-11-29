import asyncio
import json
import logging
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from src.hvac_controller import control, presence, sense
from src.hvac_controller.app import ControllerApp
from src.hvac_controller.site import SITE
from src.hvac_controller.types import ZONES, Mem, PresenceObs, Rule, TstatObs
from tests.hvac_controller.test_anticipation import fc
from tests.hvac_controller.test_core import reading, snap

K, M = SITE.persons
HOME = PresenceObs({K: "home", M: "home"})
AWAY = PresenceObs({K: "not_home", M: "not_home"})
TUE = datetime(2026, 12, 1)      # weekday: Mid-peak 06-15, On-peak 15-20
SAT = datetime(2026, 12, 5)
COOL = {z: reading(66.5) for z in ZONES}
CHARGED = {z: reading(67.6) for z in ZONES}


def away_mem(t, **kw) -> Mem:
    return Mem(presence={"away_since": (t - timedelta(hours=2)).isoformat(timespec="seconds"), "rule": presence.AWAY},
               **kw)


def tick(t, who=AWAY, mem=None, tou=None, temps=None, outdoor=None, **kw):
    s = replace(snap(now=t, tou=tou or control.cost.scheduled(t, SITE.tariff), temps=temps or COOL),
                presence=who, outdoor_f=outdoor)
    return control.step(s, away_mem(t) if mem is None else mem, SITE, dry_run=True, **kw)


def in_trip(t) -> Mem:
    """In a trip since 8 h before t; everyone away since a day before t."""
    return away_mem(t - timedelta(hours=22), trip={"since": (t - timedelta(hours=8)).isoformat(timespec="seconds"),
                             "decided": t.date().isoformat()})


def trip_events(out):
    return [(e["rule"], e["why"]) for e in out.events if e["kind"] == "presence"]


# --- ordinary absences ------------------------------------------------------------------------

def test_an_ordinary_day_absence_keeps_the_comfort_schedule():
    t = TUE.replace(hour=11)
    out = tick(t)
    assert out.status[1]["presence"]["state"] == "away"
    assert out.status[1]["band"] == {"lo": 68.0, "hi": 70.0, "rule": "comfort", "why": "comfort schedule"}
    assert out.wants["HP"].on and out.wants["HP"].rule is Rule.CALL and "68.3" in out.wants["HP"].why
    far = tick(t, who=replace(AWAY, return_at=t + timedelta(hours=9)))
    assert far.wants["HP"].on and far.status[1]["band"]["lo"] == 68.0
    assert tick(SAT.replace(hour=13)).status[1]["band"]["lo"] == 68.0


def test_an_empty_house_on_peak_holds_only_the_floor():
    t = TUE.replace(hour=16)
    out = tick(t)
    assert out.status[1]["band"]["lo"] == 65.0 and out.status[1]["band"]["rule"] == "policy.away_peak"
    assert not out.wants["HP"].on and out.wants["HP"].rule is Rule.AWAY_PEAK
    assert tick(t, temps={z: reading(65.1) for z in ZONES}).wants["HP"].rule is Rule.CALL     # 65.3 target
    floor = tick(t, temps={**COOL, "FIRST": reading(66.0, coldest=64.8)})
    assert floor.wants["HP"].on and floor.wants["HP"].rule is Rule.FLOOR
    # 18:45: the 20:00 step back to 68 is inside the recovery lead, but nothing warms up on-peak.
    assert not tick(t.replace(hour=18, minute=45)).wants["HP"].on
    assert tick(t.replace(hour=20, minute=0)).wants["HP"].rule is Rule.CALL
    holiday = tick(t, tou="Off-peak")
    assert holiday.wants["HP"].rule is Rule.CALL and holiday.status[1]["band"]["rule"] == "comfort"


def test_the_pre_peak_charge_runs_while_away_and_a_peak_return_brings_home_rules():
    pre = tick(TUE.replace(hour=14, minute=10), temps={z: reading(69.0) for z in ZONES})
    assert pre.wants["HP"].on and pre.wants["HP"].rule is Rule.PREHEAT
    back = tick(TUE.replace(hour=17), who=HOME, outdoor=5.0)
    assert back.wants["HP"].rule is Rule.CALL and back.status[1]["band"]["lo"] == 68.0


def test_a_return_inside_on_peak_is_aimed_at_the_peak_start():
    t = TUE.replace(hour=13, minute=40)
    out = tick(t, who=replace(AWAY, return_at=t.replace(hour=17, minute=0)))
    p = out.status[1]["presence"]
    assert p["return_at"] == "2026-12-01T15:00" and "before On-peak" in p["why"]
    evening = tick(t, who=replace(AWAY, return_at=t.replace(hour=21, minute=0)))
    assert evening.status[1]["presence"]["return_at"] == "2026-12-01T21:00"


# --- trip mode -------------------------------------------------------------------------------

def test_still_away_at_0230_with_no_return_enters_trip_mode():
    t = SAT.replace(hour=2, minute=30)
    out = tick(t)
    assert out.mem.trip["since"] == t.isoformat(timespec="seconds")
    assert trip_events(out) == [(presence.TRIP, "away at 02:30, no return time")]
    trip = out.status[1]["presence"]["trip"]
    assert trip == {"on": True, "since": "2026-12-05T02:30:00", "decided": "2026-12-05", "returning": None}
    assert out.status[1]["band"]["rule"] == "policy.trip" and out.status[1]["band"]["lo"] == 65.0
    later = tick(SAT.replace(hour=10), mem=out.mem)
    assert not later.wants["HP"].on and later.wants["HP"].rule is Rule.TRIP and trip_events(later) == []
    assert later.status[1]["band"] == {"lo": 65.0, "hi": 67.0, "rule": "policy.trip",
                                       "why": "trip since Sat 02:30: away band"}


def test_trip_mode_is_skipped_for_a_near_return_a_return_under_way_or_anyone_home():
    t = SAT.replace(hour=2, minute=30)
    assert not tick(t, who=replace(AWAY, return_at=t + timedelta(hours=10))).mem.trip["since"]
    assert tick(t, who=replace(AWAY, return_at=t + timedelta(hours=14))).mem.trip["since"]
    assert not tick(t, who=replace(AWAY, nearest_dir="towards", nearest_km=30.0)).mem.trip["since"]
    home = tick(t, who=HOME, mem=Mem())
    assert not home.mem.trip["since"] and home.mem.trip["decided"] == "2026-12-05"
    # Decided once a morning: everyone gone by 03:00 doesn't start a trip that day.
    assert not tick(t.replace(hour=3), mem=replace(away_mem(t), trip=home.mem.trip)).mem.trip["since"]
    assert not tick(t.replace(hour=2, minute=0)).mem.trip.get("decided")
    assert not tick(t.replace(hour=5, minute=30)).mem.trip.get("decided")


def test_a_return_time_ends_the_trip_its_lead_before_the_return():
    ret = SAT.replace(day=6, hour=17)
    who = replace(AWAY, return_at=ret)
    assert tick(ret - timedelta(hours=3, minutes=1), who=who, mem=in_trip(ret)).mem.trip["since"]
    out = tick(ret - timedelta(hours=3), who=who, mem=in_trip(ret))
    assert not out.mem.trip["since"] and out.wants["HP"].rule is Rule.CALL
    assert trip_events(out) == [(presence.TRIP_END, "recover for Sun 17:00 from 14:00")]
    cold = tick(ret - timedelta(hours=4, minutes=30), who=who, mem=in_trip(ret), outdoor=5.0)
    assert not cold.mem.trip["since"]       # 3 h plus the 1.5 h cold-night extra


def test_a_return_in_the_night_band_keeps_the_trip_through_the_evening():
    ret = SAT.replace(day=6, hour=21, minute=30)
    who = replace(AWAY, return_at=ret)
    assert tick(ret - timedelta(hours=3), who=who, mem=in_trip(ret)).mem.trip["since"]
    assert tick(ret - timedelta(minutes=5), who=who, mem=in_trip(ret)).mem.trip["since"]


def test_a_trip_return_in_on_peak_recovers_before_the_peak_and_never_starts_on_peak():
    mon = datetime(2026, 12, 7)
    who = replace(AWAY, return_at=mon.replace(hour=17))
    assert tick(mon.replace(hour=11, minute=59), who=who, mem=in_trip(mon)).mem.trip["since"]
    assert not tick(mon.replace(hour=12), who=who, mem=in_trip(mon)).mem.trip["since"]
    late = replace(AWAY, return_at=mon.replace(hour=20, minute=30))
    for h, m in ((17, 30), (19, 59)):
        held = tick(mon.replace(hour=h, minute=m), who=late, mem=in_trip(mon))
        assert held.mem.trip["since"] and not held.wants["HP"].on, (h, m)
    assert not tick(mon.replace(hour=20), who=late, mem=in_trip(mon)).mem.trip["since"]
    on_way = replace(AWAY, nearest_dir="towards", nearest_km=20.0)
    assert tick(mon.replace(hour=16), who=on_way, mem=in_trip(mon)).mem.trip["since"]


def test_a_return_under_way_ends_the_trip():
    t = SAT.replace(hour=13)
    near = tick(t, who=replace(AWAY, nearest_dir="towards", nearest_km=50.0), mem=in_trip(t))
    assert not near.mem.trip["since"] and trip_events(near) == [(presence.TRIP_END, "return under way: heading home, 50 km out")]
    assert tick(t, who=replace(AWAY, nearest_dir="towards", nearest_km=70.0), mem=in_trip(t)).mem.trip["since"]
    assert tick(t, who=replace(AWAY, nearest_dir="away_from", nearest_km=20.0), mem=in_trip(t)).mem.trip["since"]
    eta = t + timedelta(hours=1)
    first = tick(t, who=replace(AWAY, tess_eta=eta, tess_km=50.0), mem=in_trip(t))
    assert first.mem.trip["since"] and first.mem.trip["tess"] == [50.0, False]
    closing = tick(t + timedelta(minutes=2), who=replace(AWAY, tess_eta=eta, tess_km=48.0), mem=first.mem)
    assert not closing.mem.trip["since"]
    assert closing.status[1]["presence"]["trip"]["returning"] == "Tess due 14:00, 48 km out and closing"
    leaving = tick(t + timedelta(minutes=2), who=replace(AWAY, tess_eta=eta, tess_km=52.0), mem=first.mem)
    assert leaving.mem.trip["since"]
    far_eta = tick(t + timedelta(minutes=2), who=replace(AWAY, tess_eta=t + timedelta(hours=3), tess_km=48.0),
                   mem=first.mem)
    assert far_eta.mem.trip["since"]


def test_anyone_home_or_rising_co2_ends_the_trip_at_once_even_on_peak():
    mon = datetime(2026, 12, 7, 16)
    out = tick(mon, who=HOME, mem=in_trip(mon), outdoor=5.0)
    assert not out.mem.trip["since"] and out.wants["HP"].rule is Rule.CALL
    assert trip_events(out)[-1] == (presence.TRIP_END, f"{K}, {M} home: home rules")
    mem = in_trip(mon)
    mem.presence["co2"] = [[(mon - timedelta(minutes=50 - i * 10)).isoformat(timespec="seconds"), 600.0 + i * 10]
                           for i in range(5)]
    mem.presence["co2_key"] = ["Main bedroom", "Medium"]
    veto = tick(mon, who=replace(AWAY, co2_ppm=660.0, co2_room="Main bedroom", erv_mode="Medium"), mem=mem)
    assert veto.status[1]["presence"]["rule"] == presence.CO2_RISING and not veto.mem.trip["since"]


def test_trip_mode_survives_a_restart(tmp_path):
    clock = [SAT.replace(hour=2, minute=30)]

    class Http:
        async def get(self, path):
            return [{"entity_id": p, "state": "not_home", "attributes": {}} for p in SITE.persons]

        async def post(self, path, body):
            pass

    def app():
        a = ControllerApp(logging.getLogger("t.away"), {}, {}, http=Http(), clock=lambda: clock[0],
                          state_dir=str(tmp_path))
        a.load()
        return a

    first = app()
    first.mem = away_mem(clock[0])
    asyncio.run(first.tick())
    assert first.mem.trip["since"]
    clock[0] = SAT.replace(hour=9)
    second = app()
    assert second.mem.trip == first.mem.trip
    asyncio.run(second.tick())
    assert second.mem.trip["since"] == "2026-12-05T02:30:00"
    journal = [json.loads(line) for line in open(second.log_path)]
    assert [j["rule"] for j in journal if j["kind"] == "presence" and j["rule"].startswith("presence.trip")] == [
        presence.TRIP]


# --- coasting with someone home --------------------------------------------------------------

def test_a_mild_on_peak_at_home_coasts_from_the_pre_peak_charge():
    t = TUE.replace(hour=16)
    mild = tick(t, who=HOME, outdoor=30.0, temps=CHARGED)
    assert not mild.wants["HP"].on and mild.wants["HP"].rule is Rule.PEAK_COAST
    assert tick(t, who=HOME, outdoor=30.0).wants["HP"].on       # under the coast low of 67
    assert mild.status[1]["band"]["lo"] == 67.0 and mild.status[1]["band"]["rule"] == "policy.peak_coast"
    assert mild.status[1]["outlook"]["coast"] and mild.status[1]["outlook"]["peak_low_f"] == 30.0
    assert not tick(t.replace(hour=18, minute=45), who=HOME, outdoor=30.0, temps=CHARGED).wants["HP"].on
    for cold in (15.0, 2.0):
        out = tick(t, who=HOME, outdoor=cold, temps=CHARGED)
        assert out.wants["HP"].rule is Rule.CALL and out.status[1]["band"]["lo"] == 68.0, cold
    assert tick(t, who=HOME, temps=CHARGED).wants["HP"].rule is Rule.CALL    # no temperature at all: no coast


def test_the_coast_reads_the_coldest_of_now_and_the_rest_of_the_peak():
    t = TUE.replace(hour=15, minute=10)
    cold_evening = fc(t, temp=lambda h: 30.0 if h.hour < 18 else 12.0)
    assert tick(t, who=HOME, outdoor=30.0, fc=cold_evening, temps=CHARGED).wants["HP"].rule is Rule.CALL
    after_peak = fc(t, temp=lambda h: 30.0 if h.hour <= 20 else 0.0)
    assert tick(t, who=HOME, outdoor=30.0, fc=after_peak, temps=CHARGED).wants["HP"].rule is Rule.PEAK_COAST
    assert tick(t, who=HOME, outdoor=14.0, fc=fc(t, temp=40.0)).wants["HP"].rule is Rule.CALL


def test_the_pre_peak_run_stops_at_the_coast_instead_of_finishing_its_minimum_run():
    pre = tick(TUE.replace(hour=14, minute=45), who=HOME, outdoor=30.0, temps={z: reading(69.5) for z in ZONES})
    assert pre.wants["HP"].rule is Rule.PREHEAT and pre.mem.latch["HP"]["slots_on"] == 1
    warm = {z: reading(70.0) for z in ZONES}
    coast = tick(TUE.replace(hour=15), who=HOME, outdoor=30.0, temps=warm, mem=pre.mem)
    assert not coast.wants["HP"].on and coast.wants["HP"].rule is Rule.PEAK_COAST
    cold = tick(TUE.replace(hour=15), who=HOME, outdoor=5.0, temps=warm, mem=pre.mem)
    assert cold.wants["HP"].rule is Rule.MIN_RUN


def test_radiant_backing_up_a_downed_heat_pump_does_not_coast():
    s = replace(snap(now=TUE.replace(hour=16), tou="On-peak", temps=COOL), presence=HOME, outdoor_f=30.0)
    s = replace(s, tstats={**s.tstats, "HP": TstatObs(False)})
    out = control.step(s, Mem(), SITE, dry_run=True)
    assert out.status[1]["band"]["rule"] == "policy.peak_coast"
    backed = [out.wants[c] for c in ("RAD_WEST", "RAD_FIRST")]
    assert any(w.on and w.rule is Rule.BACKUP and "68.3" in w.why for w in backed)


# --- sensing ---------------------------------------------------------------------------------

def _st(v, **attrs):
    iso = "2026-12-01T13:00:00+00:00"
    return {"state": v, "attributes": attrs, "last_changed": iso, "last_updated": iso, "last_reported": iso}


def test_sense_reads_return_signals_and_treats_missing_as_no_signal():
    now = TUE.replace(hour=8)
    lat, lon = SITE.location
    states = {SITE.tess_eta: _st("2026-12-01T14:30:00+00:00"),
              SITE.tess_tracker: _st("not_home", latitude=lat + 0.45, longitude=lon),
              SITE.nearest_distance: _st("163973"), SITE.nearest_direction: _st("towards")}
    o = sense.presence(states, now, SITE)
    assert o.tess_eta == datetime(2026, 12, 1, 9, 30)
    assert o.tess_km == pytest.approx(50.0, abs=0.2) and o.nearest_km == pytest.approx(50.0, abs=0.1)
    assert o.nearest_dir == "towards"
    gone = {SITE.tess_eta: _st("unknown"), SITE.tess_tracker: _st("unavailable", latitude=lat, longitude=lon),
            SITE.nearest_distance: _st("unavailable"), SITE.nearest_direction: _st("unknown")}
    for st in (gone, {}, {SITE.tess_tracker: _st("home")}):
        o = sense.presence(st, now, SITE)
        assert (o.tess_eta, o.tess_km, o.nearest_km, o.nearest_dir) == (None,) * 4


def test_new_entities_are_on_the_read_list():
    assert {"sensor.tess_arrival_time", "device_tracker.tess_location_tracker", "sensor.home_nearest_distance",
            "sensor.home_nearest_direction_of_travel"} <= SITE.read_list()
