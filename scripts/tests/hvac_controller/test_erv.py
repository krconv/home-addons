"""ERV intents: the rule table over every CO2 band x TOU x presence x radon x frost, hysteresis,
and how intents compare with automation.erv_control."""
import itertools
import pytest

from src.hvac_controller import erv
from src.hvac_controller.types import ErvObs, Presence

CO2 = (None, 600.0, 900.0, 1100.0, 1300.0)
TOU = (None, "Off-peak", "Mid-peak", "On-peak")
RADON = (None, False, True)
PROBE = (None, 45.0, 34.0, 30.0)   # warm, between engage and release, frosting
LATCH = (False, True)


def spec(co2, tou, away, radon, probe, co2_was_high, was_frosting):
    """The day-4 contract, written out independently of the table."""
    frost = probe is not None and (probe < 33 or (was_frosting and probe < 35))
    high = co2 is not None and (co2 > 1200 or (co2_was_high and co2 >= 1000))
    if frost:
        return "Minimum"
    if high:
        return "Maximum"
    if co2 is None or radon is None or radon:
        return "Medium"
    if away or (tou == "On-peak" and co2 < 800):
        return "Minimum"
    return "Medium"


def who(away: bool) -> Presence:
    return Presence(away, "presence.away" if away else "presence.person_home", "")


@pytest.mark.parametrize("co2,tou,away,radon,probe,co2_was_high,was_frosting",
                         list(itertools.product(CO2, TOU, (False, True), RADON, PROBE, LATCH, LATCH)))
def test_rule_table_matches_the_contract_everywhere(co2, tou, away, radon, probe, co2_was_high, was_frosting):
    obs = ErvObs("Medium", True, radon, probe)
    got, mem = erv.decide(obs, co2, tou, who(away), {"co2_high": co2_was_high, "frost": was_frosting})
    assert got.mode == spec(co2, tou, away, radon, probe, co2_was_high, was_frosting)
    assert got.mode != "Off"
    assert dict((r, m) for r, m, _ in erv.RULES)[got.rule] == got.mode
    assert got.why
    assert mem["co2_high"] == (co2 is not None and (co2 > 1200 or (co2_was_high and co2 >= 1000)))


def test_co2_hysteresis_holds_maximum_until_under_1000():
    obs, home, mem = ErvObs("Medium", True, False, 45.0), who(False), {}
    modes = []
    for ppm in (1150, 1250, 1100, 1001, 999, 1100):
        got, mem = erv.decide(obs, ppm, "Off-peak", home, mem)
        modes.append(got.mode)
    assert modes == ["Medium", "Maximum", "Maximum", "Maximum", "Medium", "Medium"]


def test_frost_wins_over_high_co2_and_says_so_and_unknown_probe_releases():
    got, mem = erv.decide(ErvObs("Maximum", True, False, 31.0), 1400, "Off-peak", who(False), {})
    assert (got.mode, got.rule) == ("Minimum", erv.FROST) and "overrides CO2 high" in got.why
    got, mem = erv.decide(ErvObs("Maximum", True, False, 34.0), 1400, "Off-peak", who(False), mem)
    assert got.rule == erv.FROST
    got, _ = erv.decide(ErvObs("Maximum", True, False, None), 1400, "Off-peak", who(False), mem)
    assert got.rule == erv.CO2_HIGH


def test_erv_control_as_documented_is_off_on_peak_with_low_co2():
    assert erv.erv_control(600, "On-peak") == "Off"
    assert erv.erv_control(900, "On-peak") == "Maximum"
    assert erv.erv_control(900, "Mid-peak") == "Medium"
    assert erv.erv_control(1250, "Off-peak") == "Maximum"
    assert erv.erv_control(None, "Off-peak") is None and erv.erv_control(600, None) is None


@pytest.mark.parametrize("actual,automation,expected", [
    ("Minimum", True, "agree"),
    ("Off", True, "policy"),      # erv_control's documented on-peak Off; the rules want Minimum
    ("Maximum", True, "drift"),   # neither the rules nor erv_control would run Maximum here
    ("Maximum", False, "test"),   # erv_control off: the owner's CO2 test
    ("Off", None, "unknown"),
    (None, True, "unknown"),
])
def test_agreement_tells_policy_from_drift_and_owner_tests(actual, automation, expected):
    got, _ = erv.decide(ErvObs(actual, automation, False, 45.0), 600, "On-peak", who(False), {})
    assert got.mode == "Minimum" and got.would == "Off"
    assert got.agreement == expected
    assert got.status()["erv_control"] == {"on": automation, "would": "Off", "agrees": False}


def test_the_owners_co2_test_reads_as_test_not_drift():
    """11-28: erv_control off, ERV on Maximum by hand, CO2 507, radon off, Saturday."""
    got, _ = erv.decide(ErvObs("Maximum", False, False, 51.9), 507, "Off-peak", who(True), {})
    assert (got.mode, got.rule, got.agreement) == ("Minimum", erv.AWAY, "test")
