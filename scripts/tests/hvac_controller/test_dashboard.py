"""The flat dashboard sensors, derived from the status the controller publishes."""
import copy
from dataclasses import replace

import pytest

from src.hvac_controller import control, dashboard
from src.hvac_controller.site import SITE
from src.hvac_controller.types import ZONES, Mem, Reading, Tier
from tests.hvac_controller.test_core import reading, snap

P = "sensor.hvac_controller_"
FIRST_COLD = Reading(66.0, 64.9, Tier.ROOM, ("Living room", "Nook"), "Living room")
IDS = {P + k for k in ("heat_pump", "radiant_west", "radiant_first", "radiant_basement", "boiler", "coldest_room",
                       "zone_east", "zone_west", "zone_first", "zone_basement", "band", "presence", "erv", "notice",
                       "decision")}


def flat(out) -> dict:
    return dashboard.sensors(*out.status, P)


def states(out) -> dict:
    return {k[len(P):]: s for k, (s, _) in flat(out).items()}


def test_every_sensor_has_a_name_an_icon_and_a_short_state():
    out = flat(control.step(snap(temps={"FIRST": FIRST_COLD}), Mem(), SITE))
    assert set(out) == IDS
    assert all(a["friendly_name"].startswith("HVAC ") and a["icon"].startswith("mdi:") and len(s) <= 255
               for s, a in out.values())


def test_a_dry_floor_guard_reads_as_would_run_and_names_the_room():
    out = control.step(snap(temps={"FIRST": FIRST_COLD}), Mem(), SITE)
    s, f = states(out), flat(out)
    assert s["heat_pump"] == "Would run at 74 °F" and s["radiant_basement"] == "Holding 65 °F"
    assert s["radiant_west"] == "Holding" and s["band"] == "68–70 °F" and s["presence"] == "Home"
    assert s["decision"] == "Heat pump would run at 74 °F, floor guard, First 64.9 °F"
    assert f[P + "heat_pump"][1].items() >= {"on": True, "setpoint": 74, "rule": "guard.floor"}.items()
    state, attrs = f[P + "coldest_room"]
    assert state == "64.9" and attrs["room"] == "Living room" and attrs["zone"] == "First" and attrs["guard"]
    assert attrs["unit_of_measurement"] == "°F" and attrs["device_class"] == "temperature"
    assert attrs["state_class"] == "measurement"
    state, attrs = f[P + "zone_first"]
    assert state == "66.0" and attrs["summary"] == "coldest living room 64.9, floor guard"
    assert attrs["coldest_room"] == "Living room" and attrs["tier"] == "room"
    assert f[P + "band"][1] == {"friendly_name": "HVAC comfort band", "icon": "mdi:thermometer-lines",
                                "lo": 68.0, "hi": 70.0, "rule": "comfort", "why": "comfort schedule"}


def test_live_reads_as_running_and_calling():
    temps = {z: reading(69.0) for z in ZONES} | {"BASEMENT": reading(64.0)}
    s = states(control.step(snap(mode="live", temps=temps), Mem(), SITE, True))
    assert s["radiant_basement"] == "Calling at 72 °F"
    assert s["decision"].startswith("Basement radiant calling at 72 °F")
    cold = states(control.step(snap(mode="live", temps={"FIRST": FIRST_COLD}), Mem(), SITE, True))
    assert cold["heat_pump"] == "Running at 74 °F"
    blocked = states(control.step(snap(mode="live", temps={"FIRST": FIRST_COLD}), Mem(), SITE))
    assert blocked["heat_pump"] == "Would run at 74 °F"


def test_holding_says_why():
    s = states(control.step(snap(temps={z: reading(69.0) for z in ZONES}), Mem(), SITE))
    assert s["decision"] == "Holding: every room in band" and s["heat_pump"] == "Off"
    assert states(control.step(snap(mode="off"), Mem(), SITE))["decision"] == "Off: the controller is standing down"


def _status(**changes):
    out = control.step(snap(temps={z: reading(69.0) for z in ZONES}), Mem(), SITE)
    state, a = out.status
    a = copy.deepcopy(dict(a))
    for path, v in changes.items():
        *head, last = path.split("__")
        node = a
        for k in head:
            node = node[k]
        node[last] = v
    return dashboard.sensors(state, a, P)


@pytest.mark.parametrize("power, burner, want", [
    ("on", True, "Firing"), ("on", False, "Not firing"), ("off", None, "Off"), ("unavailable", None, "Unavailable")])
def test_boiler(power, burner, want):
    s, a = _status(boiler__power=power, boiler__burner=burner)[P + "boiler"]
    assert s == want and set(a) >= {"power", "ch_f", "ch_plan_f", "on_plan"}


def test_lockout_zone_tiers_presence_and_erv():
    f = _status(heat_pump__lockout={"state": "locked"},
                zones__BASEMENT={"temp": 65.0, "coldest": 64.0, "coldest_room": None, "tier": "thermostat"},
                zones__WEST={"blind": "no fresh room sensor and no thermostat reading"},
                presence__trip={"on": True, "since": "2026-11-29T02:30:00", "decided": None, "returning": None})
    assert f[P + "heat_pump"][0] == "Off: lockout"
    assert f[P + "zone_basement"][1]["summary"] == "thermostat, target 65"
    assert f[P + "zone_west"][0] == "unknown" and f[P + "zone_west"][1]["summary"].startswith("blind: ")
    assert f[P + "coldest_room"][1]["room"] == "Basement thermostat"
    assert f[P + "presence"][0] == "Trip" and f[P + "presence"][1]["since"] == "2026-11-29T02:30:00"
    erv = f[P + "erv"]
    assert erv[0] == "Medium" and set(erv[1]) >= {"actual", "match", "rule", "why"}


def test_the_notice_is_the_latest_one_sent():
    eps = {"sensor:WEST": {"since": "2026-11-30T10:00:00", "sent": "2026-11-30T10:00:00", "title": "WEST room sensors dead",
                           "message": "no WEST room sensor in 60 min", "pushed": False},
           "floor": {"since": "2026-11-30T17:47:00", "sent": "2026-11-30T18:17:00", "title": "House under the floor",
                     "message": "FIRST 63.8 F, under 64 F with the floor guard calling for heat", "pushed": True},
           "lockout": {"since": "2026-11-30T18:30:00", "sent": None}}
    s, a = _status(notify=eps)[P + "notice"]
    assert s == "Under the floor 18:17"
    assert {k: a[k] for k in ("message", "at", "sent")} == {
        "message": "FIRST 63.8 F, under 64 F with the floor guard calling for heat", "at": "2026-11-30T18:17:00", "sent": True}
    assert _status(notify={})[P + "notice"][0] == "None"


def test_notice_episodes_carry_the_message_and_whether_it_was_pushed():
    s = snap(temps={"FIRST": reading(66.0, coldest=63.8)})
    mem = Mem(floor=["FIRST"], notify={"floor": {"since": "2026-11-30T09:00:00", "sent": None, "clear": None}})
    dry = control.step(replace(s, mode="live"), mem, SITE, False, push=True)
    live = control.step(replace(s, mode="live"), mem, SITE, True, push=True)
    assert dry.notices and not dry.push and live.notices and live.push
    assert dry.status[1]["notify"]["floor"].items() >= {"title": "House under the floor", "pushed": False}.items()
    assert live.status[1]["notify"]["floor"]["pushed"] is True


def test_long_states_are_cut_to_255():
    f = _status(circuits__HP={"on": False, "setpoint": 68, "rule": "policy.satisfied", "why": "x" * 400},
                zones__EAST={"temp": 60.0, "coldest": 60.0, "coldest_room": "Main bedroom", "tier": "room"})
    assert len(f[P + "decision"][0]) == 255
