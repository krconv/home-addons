import asyncio
import logging
from datetime import date, datetime, timedelta

import pytest

from src.hvac_controller.app import ControllerApp
from tests.hvac.sim import fake_ha
from tests.hvac.sim.house import House
from tests.hvac_controller.sim import (CO2_OUT, COMFORT_F, FLOOR, PERSONS, START, STATUS, TARIFF, Agenda, CtlScenario,
                                       FakeHttp, Feed, Front, bill, bounded_problems, capacity_min, comfort_missed,
                                       controller_service_calls, living_mean, room_min, simulate, standing_problems)


@pytest.fixture(scope="module")
def shadow(tmp_path_factory):
    return simulate(CtlScenario("shadow_twin", mode="shadow", hours=48), str(tmp_path_factory.mktemp("shadow")))


def test_dry_run_holds_no_sender(tmp_path):
    app = ControllerApp(logging.getLogger("t"), {}, {}, http=FakeHttp(None, dry_run_spy=True),
                         state_dir=str(tmp_path))
    assert app.dry_run and app.sender is None


def test_spy_refuses_any_dry_run_service_call():
    world = fake_ha.World(now=None, house=House())
    http = FakeHttp(world, dry_run_spy=True)
    with pytest.raises(AssertionError):
        asyncio.run(http.post("/services/climate/set_temperature", {"entity_id": "climate.east_wing"}))
    with pytest.raises(AssertionError):
        asyncio.run(http.post("/states/sensor.hvac_lab_status", {"state": "x", "attributes": {}}))
    assert len(http.violations) == 2 and not world.commands


def test_shadow_twin_controller_writes_only_its_status(shadow):
    assert shadow.violations == []
    assert {p for _, p, _ in shadow.posts} == {f"/states/{STATUS}"}
    assert len(shadow.posts) == len(shadow.rows)
    assert shadow.world_commands, "the live baseline kept heating"
    assert shadow.rows[-1]["status"] == "rules (dry)"


def test_shadow_twin_journals_intents_with_rule_and_divergence(shadow):
    intents = [j for j in shadow.journal if j["kind"] == "intent"]
    assert intents and all(j["dry_run"] and j["rule"] and "diverges" in j for j in intents)
    assert any(j["diverges"] for j in intents)
    assert all(j["setpoint"] in (66, 68, 72, 74) and j["mode"] == "heat" for j in intents)
    assert sum(j["kind"] == "sample" for j in shadow.journal) == 48 * 4


@pytest.mark.parametrize("name,offset", [("live_nominal", 0.0), ("live_cold", -25.0)])
def test_live_controller_holds_the_floor_with_bounded_setpoints(tmp_path, name, offset):
    sc = CtlScenario(name, temp_offset=offset, hours=48, forks=6)
    res = simulate(sc, str(tmp_path))
    cap = capacity_min(sc)
    lows = room_min(res.rows)
    assert controller_service_calls(res)
    assert bounded_problems(res) == []
    assert standing_problems(res.rows) == []
    assert {z: v for z, v in lows.items() if cap[z] >= FLOOR and v < FLOOR} == {}, (lows, cap)
    # fork_and_freeze: the app dies at sampled ticks; 12 h on standing setpoints alone.
    assert len(res.forks) == 6
    for t, rows in res.forks:
        frozen = room_min(rows, settle_min=0)
        assert {z: v for z, v in frozen.items() if cap[z] >= FLOOR and v < FLOOR} == {}, (t, frozen)
        assert standing_problems([{"t": t, "tstats": {}}] * 60 + rows) == []


# --- day 2: lockout, boiler, rates ---------------------------------------------------------

MON = date(2026, 11, 30)


def _on_peak(res, day=None):
    return [x for x in res.rows if x["band"] == "On-peak" and (day is None or x["t"].date() == day)]


def test_lockout_hands_the_house_to_radiant_without_toggling_east(tmp_path):
    sc = CtlScenario("lockout", hours=36, lockout=(2, 20))
    res = simulate(sc, str(tmp_path))
    events = [(j["t"], j["what"]) for j in res.journal if j["kind"] == "lockout"]
    assert [w for _, w in events] == ["locked", "cleared"]
    locked_at, cleared_at = (datetime.fromisoformat(t) for t, _ in events)
    assert locked_at <= sc.start + timedelta(hours=2, minutes=20) and cleared_at >= sc.start + timedelta(hours=20)
    during = [x for x in res.rows if locked_at + timedelta(minutes=15) <= x["t"] < cleared_at]
    assert during and all(x["attrs"]["circuits"]["HP"]["rule"] == "policy.unusable" for x in during)
    assert all(x["attrs"]["primary"]["source"] == "RADIANT" for x in during)
    assert bounded_problems(res) == [] and standing_problems(res.rows) == []   # East never leaves heat
    cap, lows = capacity_min(sc), room_min(res.rows)
    assert all(lows[z] >= min(FLOOR, cap[z]) - 0.5 for z in lows), (lows, cap)


def test_boiler_reboot_is_reasserted_live_and_journaled_dry(tmp_path):
    live = simulate(CtlScenario("reboot_live", hours=8, boiler_reboot_h=3), str(tmp_path / "live"))
    writes = [(t, b) for t, p, b in controller_service_calls(live) if p == "/services/number/set_value"]
    reboot = START + timedelta(hours=3)
    assert len(writes) == 1 and reboot < writes[0][0] <= reboot + timedelta(minutes=2), writes
    assert live.rows[-1]["ch_setpoint"] == 110.3 and bounded_problems(live) == []
    dry = simulate(CtlScenario("reboot_dry", mode="shadow", hours=8, boiler_reboot_h=3), str(tmp_path / "dry"))
    assert dry.violations == [] and {p for _, p, _ in dry.posts} == {f"/states/{STATUS}"}
    intents = [j for j in dry.journal if j.get("rule") == "boiler.reassert_ch"]
    assert len(intents) == 1 and intents[0]["dry_run"] and intents[0]["observed"] == 99.5
    assert dry.rows[-1]["ch_setpoint"] == 99.5


@pytest.fixture(scope="module")
def peak(tmp_path_factory):
    pricey = {**TARIFF, "On-peak": 0.90}
    runs = {"default": CtlScenario("peak_default"), "pricey": CtlScenario("peak_pricey", tariff=pricey),
            "holiday": CtlScenario("peak_holiday", tariff=pricey, holidays=(MON,)),
            "missing": CtlScenario("rates_missing", tariff=pricey, rate_helpers=False)}
    return {k: simulate(sc, str(tmp_path_factory.mktemp(k))) for k, sc in runs.items()}


def test_on_peak_source_follows_delivered_cost(peak):
    assert {x["attrs"]["primary"]["source"] for x in _on_peak(peak["default"])} == {"HP"}
    pricey = _on_peak(peak["pricey"])
    assert {x["attrs"]["primary"]["source"] for x in pricey} == {"RADIANT"}
    assert {x["attrs"]["circuits"]["HP"]["rule"] for x in pricey} <= {"policy.peak_yields", "guard.floor"}
    assert _on_peak(peak["holiday"], MON) == [] and _on_peak(peak["holiday"])
    assert bill(peak["pricey"])["total"] < bill(peak["missing"])["total"]
    for res in peak.values():
        assert bounded_problems(res) == [] and standing_problems(res.rows) == []
        assert {z: v for z, v in room_min(res.rows).items() if v < FLOOR - 0.5} == {}


def test_missing_rates_keep_the_heat_pump_on_peak(peak):
    rows = _on_peak(peak["missing"])
    assert all(x["attrs"]["primary"]["source"] == "HP" and "no economic switching" in x["attrs"]["primary"]["why"]
               for x in rows)
    assert any(x["attrs"]["circuits"]["HP"]["on"] for x in rows)
    assert rows[-1]["attrs"]["cost"]["missing_rates"] == ["Mid-peak", "Off-peak", "On-peak"]


# --- day 3: forecast and occupancy ----------------------------------------------------------

TUE = START.replace(day=1, month=12, hour=0)
K, M = PERSONS


def _at(res, t):
    return next(x for x in res.rows if x["t"] == t)


def _floor_held(res, sc):
    cap = capacity_min(sc)
    return {z: v for z, v in room_min(res.rows).items() if cap[z] >= FLOOR and v < FLOOR}


@pytest.fixture(scope="module")
def front(tmp_path_factory):
    """A cold front arrives Tue 02:00, 30 F colder over 3 h: before the morning step-up, after
    the thermometer could warn of it."""
    runs = {"good": dict(feed=Feed(), forks=4), "late": dict(feed=Feed(front_late_h=4)),
            "outage": dict(feed=Feed(outage=(2, 40))), "none": dict(feed=None)}
    return {k: (simulate(sc := CtlScenario(f"front_{k}", hours=30, front=Front(14, 30), **kw),
                         str(tmp_path_factory.mktemp(k))), sc) for k, kw in runs.items()}


def test_a_forecast_front_starts_recovery_before_the_thermometer_sees_it(front):
    before = TUE + timedelta(hours=1)      # the front is still an hour out
    good, _ = front["good"]
    none, _ = front["none"]
    o = _at(good, before)["attrs"]["outlook"]
    assert o["source"] == "forecast" and o["lead_extra_h"] >= 1.0 and o["low_f"] < 20
    assert _at(none, before)["attrs"]["outlook"]["lead_extra_h"] < o["lead_extra_h"]
    assert comfort_missed(good.rows) <= comfort_missed(none.rows)
    for res, sc in front.values():
        assert _floor_held(res, sc) == {} and bounded_problems(res) == [] and standing_problems(res.rows) == []
    assert len(good.forks) == 4
    cap = capacity_min(front["good"][1])
    for t, rows in good.forks:
        assert {z: v for z, v in room_min(rows, settle_min=0).items() if cap[z] >= FLOOR and v < FLOOR} == {}, t


def test_a_forecast_outage_degrades_to_yesterday_and_still_holds_the_floor(front):
    res, sc = front["outage"]
    sources = [(x["t"], x["attrs"]["outlook"]["source"]) for x in res.rows]
    gone = next(t for t, s in sources if s == "no_forecast")
    # Hourly refreshes: the last good fetch is 13:00, an hour before the outage; it ages out at 3 h.
    assert gone == sc.start + timedelta(hours=4, minutes=1)
    assert all(s == "no_forecast" for t, s in sources if t >= gone)
    assert "TimeoutError" in res.rows[-1]["attrs"]["outlook"]["fetch_error"]
    assert [j["source"] for j in res.journal if j["kind"] == "forecast"] == ["forecast", "no_forecast"]
    assert all(x["attrs"]["outlook"]["sun_ahead"] is None for x in res.rows if x["t"] >= gone)


@pytest.fixture(scope="module")
def sunny(tmp_path_factory):
    """A cold, clear Tuesday: radiant backup would start in the morning."""
    runs = {"sun": Feed(), "blind": Feed(sun_scale=0.0)}
    return {k: simulate(CtlScenario(f"sunny_{k}", hours=36, temp_offset=-25, feed=f), str(tmp_path_factory.mktemp(k)))
            for k, f in runs.items()}


def test_sun_ahead_backs_off_morning_radiant_and_keeps_comfort(sunny):
    def radiant_min(res):
        return sum(1 for x in res.rows if x["t"].date() == TUE.date() and 6 <= x["t"].hour < 12
                   for c in ("RAD_WEST", "RAD_FIRST", "RAD_BASEMENT") if x["attrs"]["circuits"][c]["on"])
    sun, blind = sunny["sun"], sunny["blind"]
    assert any(c["rule"] == "policy.sun_ahead" for x in sun.rows for c in x["attrs"]["circuits"].values())
    assert radiant_min(sun) < radiant_min(blind)
    assert comfort_missed(sun.rows) <= comfort_missed(blind.rows) + 10
    assert {z: v for z, v in room_min(sun.rows).items() if v < FLOOR - 0.5} == {}


@pytest.fixture(scope="module")
def away(tmp_path_factory):
    """Both out Tue 08:00-17:00 with the return time set; the dog stays home."""
    ag = Agenda(away=[(K, 20, 29), (M, 20, 29)], return_h=29)
    return simulate(CtlScenario("away_day", hours=36, temp_offset=-15, feed=Feed(), agenda=ag),
                    str(tmp_path_factory.mktemp("away")))


def test_away_day_sets_back_then_prewarms_for_the_return(away):
    sc, rows = away.scenario, away.rows
    state = {x["t"]: x["attrs"]["presence"] for x in rows}
    leave, back = sc.start + timedelta(hours=20), sc.start + timedelta(hours=29)
    went = next(t for t in state if t > leave and state[t]["state"] == "away")
    assert leave + timedelta(minutes=30) <= went <= leave + timedelta(minutes=40)   # GPS lag + 30 min
    assert _at(away, leave + timedelta(hours=3))["attrs"]["band"] == {"lo": 65.0, "hi": 67.0}
    assert state[leave + timedelta(hours=3)]["away_band"]["default"]
    # The return falls On-peak, so comfort comes back at 15:00 and the house coasts the peak.
    assert _at(away, TUE.replace(hour=15, minute=5))["attrs"]["band"]["lo"] == 68.0
    assert "before On-peak" in state[TUE.replace(hour=15, minute=5)]["why"]
    assert min(living_mean(_at(away, back)["rooms"]).values()) >= COMFORT_F
    assert comfort_missed(rows) == 0 and _floor_held(away, sc) == {}
    assert [j["rule"] for j in away.journal if j["kind"] == "presence" and j["away"]] == ["presence.away"]
    co2 = [x["co2"] for x in rows if went <= x["t"] < back]
    assert co2[-1] < co2[0] and co2[-1] > CO2_OUT + 20   # the dog keeps it above outdoor


def test_gps_flaps_never_make_the_house_away(tmp_path):
    flaps = [(K, 2, 20), (M, 2.1, 20), (K, 8, 25), (M, 8.2, 25), (K, 20, 40), (M, 20.3, 15)]
    res = simulate(CtlScenario("gps_flap", hours=30, feed=Feed(), agenda=Agenda(flaps=flaps)), str(tmp_path))
    assert {x["attrs"]["presence"]["state"] for x in res.rows} == {"home"}
    rules = [j["rule"] for j in res.journal if j["kind"] == "presence"]
    assert "presence.away_pending" in rules and "presence.away" not in rules
    assert comfort_missed(res.rows) == 0


def test_shadow_with_forecast_and_occupancy_writes_only_its_status(tmp_path):
    ag = Agenda(away=[(K, 4, 10), (M, 4, 10)], return_h=10)
    res = simulate(CtlScenario("shadow_d3", mode="shadow", hours=16, feed=Feed(outage=(6, 12)), agenda=ag),
                   str(tmp_path))
    assert res.violations == [] and {p for _, p, _ in res.posts} == {f"/states/{STATUS}"}
    kinds = {j["kind"] for j in res.journal}
    assert {"presence", "forecast", "intent", "sample"} <= kinds


def test_shadow_twin_journals_a_tick_a_minute_and_no_service_call(shadow):
    ticks = [j for j in shadow.journal if j["kind"] == "tick"]
    assert len(ticks) == len(shadow.rows)
    assert all(t["mode"] == "rules (dry)" and t["erv"][0] in ("Minimum", "Medium", "Maximum") for t in ticks)
    assert not any(j["kind"] == "call" or j.get("sent") is True for j in shadow.journal)
