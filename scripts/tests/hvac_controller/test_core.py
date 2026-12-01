from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from src.hvac_controller import control, sense
from src.hvac_controller.site import SITE, Site, Thermostat
from src.hvac_controller.types import (CIRCUITS, ZONES, Band, Blind, BoilerObs, HeatPumpObs, Mem, Prices,
                                       Reading, Rule, Snapshot, Tier, TstatObs)

DAY = datetime(2026, 11, 30, 10, 0)  # Monday, Mid-peak
NIGHT = datetime(2026, 11, 30, 2, 0)
RATES = {"Off-peak": 0.18188, "Mid-peak": 0.18887, "On-peak": 0.60857}
PRICES = Prices(RATES, 3.83, propane_default=True)
HP_IDLE = HeatPumpObs(compressor=False, power_w=5.0)
HP_RUNNING = HeatPumpObs(compressor=True, power_w=3000.0)
BOILER_ON = BoilerObs(power=True, ch_f=110.3)


def reading(v: float, coldest: float | None = None) -> Reading:
    return Reading(v, v if coldest is None else coldest, Tier.ROOM, ("r",))


def snap(now=DAY, temps=None, tou="Mid-peak", available=True, mode="dry", setpoint=None, hp=HP_IDLE,
         boiler=BOILER_ON, prices=PRICES) -> Snapshot:
    """Thermostats show their hold unless `setpoint` says otherwise."""
    temps = {z: reading(69.0) for z in ZONES} | (temps or {})
    obs = {c: TstatObs(True, "heat", setpoint or SITE.thermostats[c].hold_f, 68.0, "idle") if available
           else TstatObs(False) for c in CIRCUITS}
    return Snapshot(now, mode, temps, obs, tou, hp, boiler, prices)


def run(s: Snapshot, mem: Mem = Mem(), dry_run=True, **kw):
    """Live: the mode helper says Live and the add-on option permits it."""
    return control.step(s if dry_run else replace(s, mode="live"), mem, SITE, not dry_run, **kw)


def bounded(out) -> None:
    for c, w in out.wants.items():
        t = SITE.thermostats[c]
        assert t.setpoint(w.on) in (t.hold_f, t.call_f)
        assert 64 <= t.setpoint(w.on) <= 75


def test_band_rejects_lo_under_65():
    with pytest.raises(ValueError):
        Band(64.9, 70)
    with pytest.raises(ValueError):
        Band(68, 68.5)
    assert Band(65, 70).lo == 65


def test_site_rejects_a_hold_that_leaves_the_coldest_room_under_the_backstop():
    bad = Site(**{**SITE.__dict__, "thermostats": {
        **SITE.thermostats, "RAD_FIRST": Thermostat("climate.first_floor", 65, 72, 3.0)}})
    with pytest.raises(ValueError, match="RAD_FIRST hold"):
        bad.validate()
    SITE.validate()


def test_cold_zone_calls_the_heat_pump_and_names_the_rule():
    out = run(snap(temps={"FIRST": reading(67.5)}))
    assert out.wants["HP"].on and out.wants["HP"].rule is Rule.CALL
    assert "FIRST" in out.wants["HP"].why
    bounded(out)


def test_floor_dominates_on_peak_and_hi_stop():
    # On-peak with EAST hot: FIRST's coldest room at 64.8 still calls the heat pump.
    s = snap(now=datetime(2026, 11, 30, 16, 0), tou="On-peak",
             temps={"FIRST": reading(66.5, coldest=64.8), "EAST": reading(71.5)})
    out = run(s)
    assert out.wants["HP"].rule is Rule.FLOOR and out.wants["HP"].on
    assert out.wants["RAD_FIRST"].rule is Rule.HP_CARRIES and not out.wants["RAD_FIRST"].on
    bounded(out)


def test_radiant_backs_up_a_heat_pump_that_cannot_lift_a_floor_zone():
    stuck = {"FIRST": reading(66.5, coldest=64.8)}
    out, mem = None, Mem()
    for m in range(0, 60, 5):
        out = run(snap(now=DAY + timedelta(minutes=m), temps=stuck, hp=HP_RUNNING), mem)
        mem = out.mem
        assert out.wants["HP"].rule is Rule.FLOOR and not out.wants["RAD_FIRST"].on, m
    idle = run(snap(now=DAY + timedelta(minutes=60), temps=stuck), mem)
    assert not idle.wants["RAD_FIRST"].on                   # compressor off: not the heat pump falling short
    out = run(snap(now=DAY + timedelta(minutes=61), temps=stuck, hp=HP_RUNNING), idle.mem)
    assert out.wants["RAD_FIRST"].rule is Rule.FLOOR and out.wants["RAD_FIRST"].on
    assert not out.wants["RAD_WEST"].on and out.status[1]["radiant_backup"]["FIRST"]["on"]
    rising = run(snap(now=DAY + timedelta(minutes=75), temps={"FIRST": reading(66.5, coldest=65.6)}), out.mem)
    assert rising.wants["RAD_FIRST"].on                     # on until the zone releases
    released = run(snap(now=DAY + timedelta(minutes=90), temps={"FIRST": reading(67.0, coldest=66.0)}), rising.mem)
    assert not released.wants["RAD_FIRST"].on and released.mem.backup == {}


def test_a_heat_pump_making_progress_keeps_radiant_off():
    out, mem = None, Mem()
    for m, coldest in ((0, 64.9), (30, 65.2), (60, 65.4), (90, 65.8)):
        out = run(snap(now=DAY + timedelta(minutes=m), temps={"EAST": reading(67.0, coldest=coldest)},
                       hp=HP_RUNNING), mem)
        mem = out.mem
        assert out.wants["HP"].rule is Rule.FLOOR and not out.wants["RAD_WEST"].on, m


def test_a_blocked_heat_pump_gets_radiant_on_a_floor_zone_at_once():
    s = snap(temps={"WEST": reading(65.0)}, available=True)
    s = replace(s, tstats={**s.tstats, "HP": TstatObs(False)})
    out = run(s)
    assert out.wants["RAD_WEST"].rule is Rule.FLOOR and out.wants["RAD_WEST"].on


def test_basement_holds_65_with_a_small_swing():
    def basement(m, v, mem):
        return run(snap(now=NIGHT + timedelta(minutes=m), temps={"BASEMENT": reading(v)}), mem)
    assert basement(0, 65.5, Mem()).wants["RAD_BASEMENT"].rule is Rule.SATISFIED
    on = basement(0, 65.2, Mem())
    assert on.wants["RAD_BASEMENT"].rule is Rule.CALL and on.wants["RAD_BASEMENT"].on
    still = basement(30, 65.7, on.mem)
    assert still.wants["RAD_BASEMENT"].on                   # runs to 65.3 + 0.5
    done = basement(45, 65.8, still.mem)
    assert not done.wants["RAD_BASEMENT"].on
    for t in (DAY, NIGHT):
        assert run(snap(now=t, temps={"BASEMENT": reading(66.0)})).wants["RAD_BASEMENT"].rule is Rule.SATISFIED


def test_floor_guard_has_hysteresis():
    out = run(snap(temps={"WEST": reading(65.0)}))
    assert out.wants["HP"].rule is Rule.FLOOR
    out2 = run(snap(now=DAY + timedelta(minutes=1), temps={"WEST": reading(65.5)}), out.mem)
    assert out2.wants["HP"].rule is Rule.FLOOR
    out3 = run(snap(now=DAY + timedelta(minutes=2), temps={"WEST": reading(66.0)}), out2.mem)
    assert out3.wants["HP"].rule is not Rule.FLOOR


def test_hi_stop_turns_a_circuit_off():
    mem = run(snap(temps={"FIRST": reading(66.5)})).mem
    out = run(snap(now=DAY + timedelta(minutes=1), temps={"FIRST": reading(66.5), "EAST": reading(71.2)}), mem)
    assert not out.wants["HP"].on and out.wants["HP"].rule is Rule.HI_STOP


def test_blind_zone_delegates_to_its_thermostat_hold():
    out = run(snap(temps={"BASEMENT": Blind("x")}))
    assert out.wants["RAD_BASEMENT"].rule is Rule.BLIND and not out.wants["RAD_BASEMENT"].on
    blind_above = {z: Blind("x") for z in ("EAST", "WEST", "FIRST")}
    out = run(snap(temps=blind_above))
    assert all(out.wants[c].rule is Rule.BLIND and not out.wants[c].on for c in ("HP", "RAD_WEST", "RAD_FIRST"))
    bounded(out)


def test_preheat_rides_to_band_hi_before_on_peak():
    out = run(snap(now=datetime(2026, 11, 30, 14, 10), temps={z: reading(69.0) for z in ZONES}))
    assert out.wants["HP"].on and out.wants["HP"].rule is Rule.PREHEAT
    holiday = run(snap(now=datetime(2026, 11, 30, 14, 10), tou="Off-peak"))
    assert not holiday.wants["HP"].on


def test_recover_starts_the_heat_pump_before_0530():
    early = run(snap(now=datetime(2026, 11, 30, 4, 15), temps={z: reading(66.5) for z in ZONES}))
    assert early.wants["HP"].on
    asleep = run(snap(now=NIGHT, temps={z: reading(66.5) for z in ZONES}))
    assert not asleep.wants["HP"].on


def test_one_radiant_at_a_time():
    out = run(snap(now=datetime(2026, 11, 30, 4, 30), temps={z: reading(65.4) for z in ZONES} |
                   {"BASEMENT": reading(66.0)}))
    on = [c for c in ("RAD_WEST", "RAD_FIRST", "RAD_BASEMENT") if out.wants[c].on and out.wants[c].rule is not Rule.FLOOR]
    assert len(on) <= 1


def test_policy_decision_holds_for_the_slot_and_is_idempotent():
    out = run(snap(temps={"FIRST": reading(67.5)}))
    later = run(snap(now=DAY + timedelta(minutes=5), temps={"FIRST": reading(68.6)}), out.mem)
    assert later.wants["HP"].on and later.switches == ()


def test_unavailable_thermostats_make_circuits_unusable_but_setpoints_stay_bounded():
    out = run(snap(available=False, temps={z: reading(66.0) for z in ZONES}))
    assert not out.wants["HP"].on and out.wants["HP"].rule is Rule.UNUSABLE
    bounded(out)


@pytest.mark.parametrize("hour", range(0, 24, 3))
@pytest.mark.parametrize("t", [63.0, 65.0, 67.0, 69.0, 71.5])
@pytest.mark.parametrize("tou", ["Off-peak", "Mid-peak", "On-peak", None])
def test_bounded_setpoints_in_every_branch(hour, t, tou):
    for dry in (True, False):
        out = run(snap(now=DAY.replace(hour=hour), tou=tou, temps={z: reading(t) for z in ZONES}), dry_run=dry)
        bounded(out)
        if t <= 65.0:
            assert out.wants["HP"].on and out.wants["RAD_BASEMENT"].on, out.wants


def test_off_after_live_holds_once_then_hands_off():
    live = run(snap(setpoint=72), dry_run=False)
    assert live.live and live.mem.live and live.status[0] == "rules"
    out = control.step(snap(now=DAY + timedelta(minutes=1), mode="off", setpoint=72), live.mem, SITE, True)
    assert out.live and {s.source for s in out.switches} == set(CIRCUITS) and not any(s.on for s in out.switches)
    assert out.status[0] == "off" and all(w.rule is Rule.KILL for w in out.wants.values())
    again = control.step(snap(now=DAY + timedelta(minutes=10), mode="off", setpoint=72), out.mem, SITE, True)
    assert again.switches == () and not again.live and again.status[0] == "off"


def test_off_that_was_not_writing_writes_nothing():
    dry = run(snap(setpoint=72))
    for allowed in (True, False):
        out = control.step(snap(now=DAY + timedelta(minutes=1), mode="off", setpoint=72), dry.mem, SITE, allowed)
        assert out.switches == () and not out.live and out.status[0] == "off"
        assert out.status[1]["control"] == {"mode": "off", "live_allowed": allowed, "writing": False}
        assert out.mem.intent == {} and out.mem.latch == {}


@pytest.mark.parametrize("mode, allowed, live, state", [
    ("dry", False, False, "rules (dry)"),
    ("dry", True, False, "rules (dry)"),
    ("live", True, True, "rules"),
    ("live", False, False, "rules (dry, live not allowed)"),
])
def test_mode_and_the_gate_decide_live_per_tick(mode, allowed, live, state):
    s = snap(mode=mode, temps={"FIRST": reading(67.5)})
    out = control.step(s, Mem(), SITE, allowed, push=True)
    assert out.live is live and out.push is live and out.mem.live is live and out.status[0] == state
    assert out.status[1]["control"] == {"mode": mode, "live_allowed": allowed, "writing": live}
    blocked = control.step(replace(s, mode="dry"), Mem(), SITE, allowed)
    if not live:
        assert (out.wants, out.switches, out.ch) == (blocked.wants, blocked.switches, blocked.ch)


def test_a_mode_change_takes_effect_on_the_next_tick():
    s = snap(temps={"FIRST": reading(67.5)})
    dry = control.step(s, Mem(), SITE, True)
    live = control.step(replace(s, now=DAY + timedelta(minutes=1), mode="live"), dry.mem, SITE, True)
    assert not dry.live and live.live and [x.source for x in live.switches] == ["HP"]
    back = control.step(replace(s, now=DAY + timedelta(minutes=2)), live.mem, SITE, True)
    assert back.live and not back.mem.live and back.status[0] == "hand-back"
    assert {(x.source, x.on) for x in back.switches} == {(c, False) for c in CIRCUITS}
    dry_again = control.step(replace(s, now=DAY + timedelta(minutes=3)), back.mem, SITE, True)
    assert not dry_again.live and dry_again.status[0] == "rules (dry)"


def test_leaving_live_with_the_gate_shut_writes_nothing():
    s = snap(temps={"FIRST": reading(67.5)})
    out = control.step(s, Mem(live=True), SITE, False)
    assert not out.live and out.switches == ()


def test_a_floor_zone_climbing_off_its_low_waits_for_twice_the_backup_delay():
    """11-29 night: the heat pump lifted the north bedroom from 63.6 to 65.6 in under an hour;
    radiant would have fired at the hour mark anyway."""
    out, mem = None, Mem()
    for m in range(0, 121, 5):
        coldest = 64.6 - 0.02 * m if m < 30 else min(64.0 + 0.015 * (m - 30), 64.95)   # low at 30, climbing
        out = run(snap(now=DAY + timedelta(minutes=m), temps={"WEST": reading(67.0, coldest=coldest)},
                       hp=HP_RUNNING), mem)
        mem = out.mem
        assert out.wants["RAD_WEST"].on == (m >= 120), m


def test_live_reconcile_waits_for_the_poll_and_caps_sends():
    s = snap(temps={"FIRST": reading(67.5)})
    out = run(s, dry_run=False)
    assert [x.source for x in out.switches] == ["HP"]
    soon = run(replace(s, now=DAY + timedelta(minutes=3)), out.mem, dry_run=False)
    assert soon.switches == ()
    polled = run(replace(s, now=DAY + timedelta(minutes=4),
                         tstats={**s.tstats, "HP": TstatObs(True, "heat", 74, 68.0)}), out.mem, dry_run=False)
    assert polled.switches == ()
    busy = Mem(sent={"HP": [(DAY - timedelta(minutes=m)).isoformat() for m in (50, 40, 30, 20)]})
    assert run(s, busy, dry_run=False).switches == ()
    floor = snap(temps={"WEST": reading(64.9)})
    assert "HP" in [x.source for x in run(floor, busy, dry_run=False).switches]


def _state(v, t: datetime, **attrs):
    iso = t.replace(tzinfo=SITE.tz).isoformat()
    return {"state": str(v), "attributes": attrs, "last_changed": iso, "last_updated": iso, "last_reported": iso}


def test_sense_fuses_rooms_prefers_settled_airthings_and_never_reads_a_thermostat():
    now = DAY
    st = {
        "sensor.main_bedroom_eye_level_temperature": _state(66.0, now),
        "sensor.south_bedroom_eye_level_temperature": _state(68.0, now),
        "sensor.north_bedroom_eye_level_temperature": _state(67.0, now - timedelta(hours=2)),  # stale
        "sensor.living_room_eye_level_temperature": _state("unavailable", now),
        "sensor.nook_eye_level_temperature": _state(69.0, now),
        "sensor.dining_room_temperature": _state(65.0, now),
        "input_select.airthings_location": _state("Main bedroom", now - timedelta(hours=3)),
        "climate.west_wing": _state("heat", now, temperature=66, current_temperature=67),
        "climate.basement": _state("unavailable", now),
        "sensor.unitil_time_of_use_band": _state("Mid-peak", now),
        "input_select.hvac_controller_mode": _state("Live", now),
    }
    s = sense.read(st, now, SITE)
    assert s.temps["EAST"] == Reading(66.5, 65.0, Tier.ROOM, ("Main bedroom", "South bedroom"), "Main bedroom")
    assert isinstance(s.temps["WEST"], Blind)        # stale room; the thermostat's 67 is ignored
    assert s.temps["FIRST"].rooms == ("Nook",)
    assert isinstance(s.temps["BASEMENT"], Blind)
    assert s.tou == "Mid-peak" and s.mode == "live"
    for v, mode in (("Off", "off"), ("Dry run", "dry"), ("unavailable", "dry"), ("Bogus", "dry")):
        assert sense.read({**st, "input_select.hvac_controller_mode": _state(v, now)}, now, SITE).mode == mode
    assert sense.read({k: v for k, v in st.items() if "controller_mode" not in k}, now, SITE).mode == "dry"
    moving = {**st, "input_select.airthings_location": _state("Main bedroom", now - timedelta(minutes=30))}
    assert sense.read(moving, now, SITE).temps["EAST"].value == 67.0


def test_a_cool_north_bedroom_alone_does_not_run_the_heat_pump_but_its_floor_does():
    """11-29: an hour's call for the north bedroom left it at 66.9 with East at 70.4."""
    out = run(snap(temps={"WEST": reading(66.7)}))
    assert not out.wants["HP"].on and not out.wants["RAD_WEST"].on
    out = run(snap(temps={"WEST": reading(64.9)}))
    assert out.wants["HP"].on and out.wants["HP"].rule is Rule.FLOOR



def test_a_steady_room_stays_fresh_while_its_detector_reports():
    """12-01: the basement template held 65.4 for 81 min (its detector's 0.01 changes rounded away)."""
    now, old = DAY, DAY - timedelta(minutes=80)
    st = {"sensor.basement_eye_level_temperature": _state(65.4, old),
          "sensor.basement_smoke_detector_temperature": _state(66.96, now)}
    assert sense.read(st, now, SITE).temps["BASEMENT"].coldest == 65.4
    st["sensor.basement_smoke_detector_temperature"] = _state(66.96, old)
    assert isinstance(sense.read(st, now, SITE).temps["BASEMENT"], Blind)
