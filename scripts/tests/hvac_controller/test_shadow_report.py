"""tools/hvac_shadow_report.py over a hand-written journal, an old samples-only journal and a sim shadow day."""
import importlib.util
import io
import json
import os
import sys
from datetime import datetime, timedelta

import pytest

from tests.hvac_controller.sim import CtlScenario, simulate

_spec = importlib.util.spec_from_file_location(
    "hvac_shadow_report", os.path.join(os.path.dirname(__file__), "..", "..", "tools", "hvac_shadow_report.py"))
rep = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rep)

T0 = datetime(2026, 12, 1, 15, 0)   # Tuesday, On-peak
COST = {"Off-peak": {"HP": 14.41, "RADIANT": 48.41}, "On-peak": {"HP": 48.2, "RADIANT": 55.23}}


def tick(m, *, hp_on=True, compressor=True, east_sp=68, floor=(), erv=("Minimum", "Maximum", "test"), tou="On-peak"):
    off = [False, 66, "policy.satisfied"]
    return {"t": (T0 + timedelta(minutes=m)).isoformat(), "kind": "tick", "mode": "rules (dry)", "tou": tou,
            "want": {"HP": [hp_on, 74 if hp_on else 68, "policy.call" if hp_on else "policy.satisfied"],
                     "RAD_WEST": off, "RAD_FIRST": [False, 68, "policy.satisfied"],
                     "RAD_BASEMENT": [False, 68, "policy.satisfied"]},
            "obs": {"HP": ["heat", east_sp, "heating"], "RAD_WEST": ["heat", 66, "idle"],
                    "RAD_FIRST": ["heat", 68, "idle"], "RAD_BASEMENT": None},
            "tier": {"EAST": "room", "WEST": "room", "FIRST": "room", "BASEMENT": "thermostat"},
            "floor": list(floor), "presence": "away" if m >= 5 else "home", "outlook": "forecast",
            "erv": list(erv), "compressor": compressor, "burner": False, "boiler": "on", "lockout": "normal"}


def journal(extra=()):
    lines = [tick(m, floor=("EAST",) if 2 <= m < 4 else ()) for m in (0, 1, 2, 3, 4, 5, 9)]
    lines += [{"t": T0.isoformat(), "kind": "sample", "cost": {"usd_per_mmbtu": COST}},
              {"t": (T0 + timedelta(minutes=5)).isoformat(), "kind": "presence", "rule": "presence.away",
               "why": "everyone away since 14:30", "dry_run": True},
              {"t": T0.isoformat(), "kind": "forecast", "source": "forecast", "why": "Open-Meteo, 0.2 h old"},
              {"t": (T0 + timedelta(minutes=7)).isoformat(), "kind": "notify", "key": "floor:EAST",
               "message": "EAST coldest room 64.9 F", "to": ["notify.a", "notify.b"], "sent": False, "dry_run": True},
              *extra]
    return rep.load(json.dumps(j) for j in lines)


def test_report_counts_ticks_gaps_divergence_erv_and_cost():
    md, ok = rep.report(journal())
    assert ok
    assert "7 ticks over 10 min (70.0%); 1 gaps over 2 min." in md and "- 15:05 to 15:09, 4 min" in md
    assert "Zero service calls (dry run): PASS, 0 calls, 0 notices sent." in md
    assert "| HP | 7 min | 7 min | 7 | 0 |" in md                        # wants 74, East shows 68
    assert "| policy.call | 7 | 0 | 0 | 0 |" in md
    assert "- EAST: 15:02 to 15:03 (2 min)" in md
    assert "Minutes: home 5 min, away 2 min" in md
    assert "Agreement: test 7 min" in md and "| Minimum | Maximum | 7 |" in md
    assert "- 15:05 presence.away: everyone away since 14:30" in md
    assert "- 15:07 floor:EAST: EAST coldest room 64.9 F (to notify.a, notify.b; journal only)" in md
    assert "| HP | On-peak | 48.2 | 0.1 | 0.1 |" in md
    usd = 7 / 60 * 0.034 * 48.2
    assert f"controller ${usd:.2f}, baseline ${usd:.2f}" in md


def test_a_service_call_or_sent_notice_in_a_dry_journal_fails_and_exits_1(monkeypatch, capsys):
    call = {"t": T0.isoformat(), "kind": "call", "service": "climate/set_temperature", "data": {}}
    md, ok = rep.report(journal([call]))
    assert not ok and "FAIL, 1 calls" in md
    raw = "\n".join(json.dumps({k: v for k, v in j.items() if k != "_t"}) for j in journal([call]))
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    assert rep.main(["-"]) == 1
    assert "# hvac_controller shadow report" in capsys.readouterr().out


def test_day_filter_and_empty_day():
    md, ok = rep.report(journal(), T0.date() + timedelta(days=1))
    assert ok and "No journal lines." in md


def test_a_samples_only_journal_from_before_ticks_still_reports():
    samples = [{"t": (T0 + timedelta(minutes=15 * i)).isoformat(), "kind": "sample", "tou": "On-peak",
                "circuits": {"HP": {"on": True, "setpoint": 74, "rule": "policy.call"}},
                "zones": {"EAST": {"tier": "room"}, "BASEMENT": {"blind": "x"}},
                "presence": {"state": "home"}, "outlook": {"source": "no_forecast"},
                "observed": {"HP": {"mode": "heat", "setpoint": 68}},
                "heat_pump": {"compressor": False, "lockout": {"state": "normal"}},
                "cost": {"usd_per_mmbtu": COST}} for i in range(4)]
    md, ok = rep.report(rep.load(json.dumps(s) for s in samples))
    assert ok and "minutes from sample lines" in md and "No tick lines" in md
    assert "| HP | 1.0 h | 0 min | 60 | 60 |" in md
    assert "| BASEMENT | 1.0 h | 0 min |" in md


@pytest.fixture(scope="module")
def sim_day(tmp_path_factory):
    return simulate(CtlScenario("report", mode="shadow", hours=3), str(tmp_path_factory.mktemp("report")))


def test_report_over_a_sim_shadow_journal(sim_day):
    md, ok = rep.report(rep.load(json.dumps(j) for j in sim_day.journal))
    assert ok and "180 ticks over 180 min (100.0%); 0 gaps" in md
    assert "Zero service calls (dry run): PASS" in md and "## Cost estimate" in md and "$/MMBTU" in md
