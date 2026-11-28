from datetime import datetime, timedelta

import pytest

from src.hvac_controller import presence, sense
from src.hvac_controller.site import SITE
from src.hvac_controller.types import PresenceObs

T0 = datetime(2026, 12, 1, 8, 0)
K, M = SITE.persons
CFG = SITE.occupancy


def run(agenda, minutes, start=T0, mem=None):
    """agenda(minute) -> PresenceObs; returns the decision at each minute."""
    mem, out = mem or {}, []
    for i in range(minutes):
        p, mem, ev = presence.decide(agenda(i), start + timedelta(minutes=i), mem, CFG)
        out.append((p, ev))
    return out


def obs(k="not_home", m="not_home", co2=None, room="Main bedroom", erv="Medium", ret=None):
    return PresenceObs({K: k, M: m}, co2, room, erv, ret)


def test_away_needs_both_people_away_for_thirty_continuous_minutes():
    out = run(lambda i: obs(), 40)
    assert [p.rule for p, _ in out[:30]] == [presence.PENDING] * 30
    assert out[30][0].away and out[30][0].rule == presence.AWAY
    assert not run(lambda i: obs(m="home"), 60)[-1][0].away


def test_a_gps_flap_restarts_the_clock():
    out = run(lambda i: obs(k="home" if i == 25 else "not_home"), 60)
    assert out[25][0].rule == presence.PERSON_HOME
    assert not any(p.away for p, _ in out[:56]) and out[56][0].away


@pytest.mark.parametrize("state", [None])
def test_unknown_or_unavailable_counts_as_home(state):
    out = run(lambda i: obs(k=state), 90)
    assert not any(p.away for p, _ in out) and out[-1][0].rule == presence.UNKNOWN
    assert out[-1][1]["persons"][K] == "unknown"
    assert run(lambda i: PresenceObs({}), 90)[-1][0].rule == presence.UNKNOWN


def leave_at_60(**kw):
    """The household leaves an hour in; CO2 has been sampled all along."""
    return lambda i: obs(k="home" if i < 60 else "not_home", **{k: f(i) for k, f in kw.items()})


def test_rising_co2_vetoes_away_but_flat_or_pet_level_co2_does_not():
    rising = run(leave_at_60(co2=lambda i: 600 + 0.5 * i), 180)        # 30 ppm/h: someone is in there
    assert not any(p.away for p, _ in rising)
    assert rising[-1][0].rule == presence.CO2_RISING and rising[-1][1]["co2"]["slope_ppm_h"] == pytest.approx(30, abs=1)
    assert run(leave_at_60(co2=lambda i: 600 + 0.1 * i), 120)[-1][0].away   # a dog, ~6 ppm/h
    assert run(leave_at_60(co2=lambda i: 450.0), 120)[-1][0].away
    falling = run(leave_at_60(co2=lambda i: 900 - 2 * i), 120)
    assert falling[-1][0].away


def test_a_co2_rise_after_an_airthings_move_or_erv_change_or_gap_does_not_count():
    # A move into an occupied-smelling room: CO2 steps up, then holds flat.
    moved = run(lambda i: obs(co2=700.0 if i >= 50 else 500.0, room="Nook" if i >= 50 else "Main bedroom"), 120)
    assert all(p.rule != presence.CO2_RISING for p, _ in moved)
    assert moved[50][1]["co2"]["slope"] == "Airthings moved: restarted"
    erv = run(lambda i: obs(co2=700.0 if i >= 50 else 500.0, erv="Off" if i >= 50 else "Medium"), 120)
    assert all(p.rule != presence.CO2_RISING for p, _ in erv)
    assert erv[50][1]["co2"]["slope"] == "ERV mode changed: restarted"
    gap = run(lambda i: obs(co2=None if i == 50 else (700.0 if i > 50 else 500.0)), 120)
    assert all(p.rule != presence.CO2_RISING for p, _ in gap) and gap[50][1]["co2"]["slope"] == "no fresh CO2"


def test_co2_veto_restarts_the_away_clock():
    out = run(leave_at_60(co2=lambda i: 600 + (0.5 * i if i < 100 else 50.0)), 200)
    vetoed = [i for i, (p, _) in enumerate(out) if p.rule == presence.CO2_RISING]
    assert vetoed and out[vetoed[-1] + 1][0].rule == presence.PENDING
    assert not out[vetoed[-1] + 29][0].away


def test_return_time_rides_only_on_a_confirmed_away():
    ret = T0 + timedelta(hours=8)
    out = run(lambda i: obs(ret=ret), 31)
    assert out[29][0].return_at is None and out[30][0].return_at == ret and "back" in out[30][0].why
    assert run(lambda i: obs(ret=T0 - timedelta(hours=1)), 31)[-1][0].return_at is None


@pytest.mark.parametrize("v,want", [
    ("2026-12-01 17:00:00", datetime(2026, 12, 1, 17, 0)),
    ("17:00:00", datetime(2026, 12, 1, 17, 0)),
    ("07:00:00", datetime(2026, 12, 2, 7, 0)),
    ("2026-12-01 07:00:00", None),       # past
    ("2026-12-02", None),                # date only
    ("unknown", None), (None, None), ("soon", None),
])
def test_return_time_helper_parses_date_time_or_time_only(v, want):
    assert sense.return_at(v, T0) == want


def test_sense_reads_presence_evidence():
    iso = "2026-12-01T13:00:00+00:00"
    st = lambda s: {"state": s, "attributes": {}, "last_changed": iso, "last_updated": iso, "last_reported": iso}
    states = {K: st("Work"), M: st("unavailable"), SITE.co2: st("812"), SITE.airthings_location: st("Nook"),
              SITE.erv_mode: st("Medium")}
    o = sense.presence(states, T0, SITE)
    assert o == PresenceObs({K: "not_home", M: None}, 812.0, "Nook", "Medium", None)
    assert sense.presence(states, T0 + timedelta(minutes=20), SITE).co2_ppm is None   # stale
