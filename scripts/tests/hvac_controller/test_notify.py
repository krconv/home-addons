"""Notification episodes: debounce, at most once per episode, flaps, and what counts as needed heat."""
from dataclasses import replace
from datetime import timedelta

from src.hvac_controller import notify
from src.hvac_controller.site import SITE
from src.hvac_controller.types import Blind, BoilerObs, Mem, Reading, Tier, TstatObs
from tests.hvac_controller.test_core import DAY, reading, run, snap

OFF = BoilerObs(power=False, ch_f=None, burner=False)
NO_FLAME = BoilerObs(power=True, ch_f=110.3, burner=False)


def calling(s, circuit="RAD_FIRST", setpoint=72):
    return replace(s, tstats={**s.tstats, circuit: TstatObs(True, "heat", setpoint, 66.0, "heating")})


def ticks(make, minutes, mem=None, start=DAY):
    """Run the controller once a minute; return every notice key with its minute, and the Mem."""
    mem, out = mem or Mem(), []
    for m in range(minutes):
        step = run(make(start + timedelta(minutes=m)), mem)
        mem = step.mem
        out += [(m, n.key) for n in step.notices]
    return out, mem


def test_a_bare_boiler_power_off_never_notifies():
    got, _ = ticks(lambda t: snap(now=t, boiler=OFF), 90)
    assert got == []


def test_an_85_f_test_relay_with_the_boiler_off_is_not_needed_heat():
    got, _ = ticks(lambda t: calling(snap(now=t, boiler=OFF), setpoint=85), 90)
    assert got == []


def test_a_floor_zone_the_heat_pump_is_lifting_is_not_needed_radiant():
    got, _ = ticks(lambda t: snap(now=t, boiler=OFF, temps={"EAST": reading(67.0, coldest=64.9)}), 50)
    assert got == []   # the guard engaging at 64.9 is its job, not news
    got, _ = ticks(lambda t: snap(now=t, boiler=OFF, temps={"BASEMENT": reading(64.9)}), 50)
    assert (30, "boiler") in got


def test_needed_radiant_with_no_burner_notifies_once_after_30_minutes():
    got, mem = ticks(lambda t: calling(snap(now=t, boiler=NO_FLAME)), 120)
    assert got == [(30, "boiler")]
    assert mem.notify["boiler"]["sent"]


def test_a_burner_flash_inside_the_debounce_restarts_it():
    def make(t):
        m = (t - DAY) / timedelta(minutes=1)
        return calling(snap(now=t, boiler=replace(NO_FLAME, burner=m == 20)))
    got, _ = ticks(make, 70)
    assert got == [(51, "boiler")]


def test_floor_notice_is_one_house_episode_after_thirty_minutes_under_the_floor():
    """11-29 night journaled three floor notices in 80 minutes for rooms the guard was lifting."""
    def make(t):
        m = (t - DAY) / timedelta(minutes=1)
        west = 64.8 if m < 40 else 63.8 if m < 100 else 65.5      # engage, under the floor, back
        first = 63.9 if 60 <= m < 90 else 66.5
        return snap(now=t, temps={"WEST": reading(69.0, coldest=west), "FIRST": reading(69.0, coldest=first)})
    got, mem = ticks(make, 120)
    assert got == [(70, "floor")]
    assert "WEST 63.8 F" in mem.notify["floor"]["message"]
    again, _ = ticks(lambda t: snap(now=t, temps={"WEST": reading(69.0, coldest=63.8)}), 31, mem,
                     start=DAY + timedelta(minutes=120))
    assert again == []                        # still inside the clear window: same episode


def test_lockout_notifies_after_thirty_minutes_without_heat():
    mem = Mem(lockout={"state": "locked", "since": "2026-11-30T09:50:00"})
    got, mem = ticks(lambda t: snap(now=t), 25, mem)
    assert got == [(20, "lockout")]


def test_a_zone_blind_for_fifteen_minutes_notifies_and_a_blip_does_not():
    blip, _ = ticks(lambda t: snap(now=t, temps={"WEST": Blind("x")} if t == DAY + timedelta(minutes=3) else {}), 30)
    assert blip == []                                   # 12-01 01:03: north bedroom 'unavailable' for a minute
    got, _ = ticks(lambda t: snap(now=t, temps={"WEST": Blind("x"), "BASEMENT": Blind("x")}), 20)
    assert sorted(got) == [(15, "sensor:BASEMENT"), (15, "sensor:WEST")]


def test_update_is_at_most_once_per_episode_under_a_restart():
    c = [notify.Condition("lockout", 0.0, "t", "m")]
    mem = Mem()
    first = notify.update(c, DAY, mem)
    restored = Mem.from_json(mem.to_json())
    assert [n.key for n in first] == ["lockout"]
    assert notify.update(c, DAY + timedelta(minutes=1), restored) == ()


def test_recipients_are_whoever_is_home_else_both():
    phones = SITE.phones
    k, m = "person.kodey_converse", "person.maddy_converse"
    assert notify.recipients({k: "home", m: "not_home"}, phones) == ["notify.mobile_app_kodeys_iphone"]
    assert notify.recipients({k: "not_home", m: "not_home"}, phones) == list(phones.values())
    assert notify.recipients({k: None, m: "not_home"}, phones) == list(phones.values())
    assert notify.recipients({k: "home", m: "home"}, phones) == list(phones.values())
