import copy
import json
import os
import threading
import urllib.parse
from concurrent.futures import Future
from datetime import datetime, timedelta

import pytest

from src.hvac_controller import forecast
from src.hvac_controller.forecast import ForecastError, OpenMeteo, outlook, parse, stale
from src.hvac_controller.site import SITE

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "open_meteo.json")
FETCHED = datetime(2026, 11, 19, 0, 30)   # local; the fixture starts 11-19 00:00 local (05:00 UTC)


def payload():
    with open(FIXTURE) as f:
        return json.load(f)


class Inline:
    def submit(self, fn, *a):
        fut = Future()
        try:
            fut.set_result(fn(*a))
        except Exception as e:
            fut.set_exception(e)
        return fut


def test_parse_reads_utc_hours_into_local_time():
    fc = parse(payload(), FETCHED, SITE.tz)
    assert len(fc.hours) == 48
    assert fc.hours[0].t == datetime(2026, 11, 19, 0, 0)
    noon = next(h for h in fc.hours if h.t == datetime(2026, 11, 19, 12, 0))
    assert noon.sun_wm2 == 468.0 and noon.direct_wm2 == 389.2
    assert all(h.sun_wm2 >= h.direct_wm2 >= 0 for h in fc.hours)


def _bad(edit):
    p = payload()
    edit(p)
    return p


@pytest.mark.parametrize("bad,match", [
    (None, "no hourly"),
    ([], "no hourly"),
    (_bad(lambda p: p.update(utc_offset_seconds=-18000)), "not UTC"),
    (_bad(lambda p: p["hourly_units"].update(temperature_2m="°C")), "temperature_2m"),
    (_bad(lambda p: p["hourly_units"].pop("direct_radiation")), "direct_radiation"),
    (_bad(lambda p: p["hourly"]["shortwave_radiation"].pop()), "length"),
    (_bad(lambda p: p["hourly"]["time"].__setitem__(5, p["hourly"]["time"][4])), "consecutive"),
    (_bad(lambda p: p["hourly"]["time"].__setitem__(0, "yesterday")), "bad time"),
    (_bad(lambda p: p["hourly"]["temperature_2m"].__setitem__(0, None)), "no usable hour"),
])
def test_parse_rejects_what_it_cannot_trust(bad, match):
    with pytest.raises(ForecastError, match=match):
        parse(bad, FETCHED, SITE.tz)


def test_parse_ends_at_the_first_missing_or_implausible_hour():
    p = payload()
    p["hourly"]["temperature_2m"][30] = None
    assert len(parse(p, FETCHED, SITE.tz).hours) == 30
    p["hourly"]["shortwave_radiation"][10] = 5000
    assert len(parse(p, FETCHED, SITE.tz).hours) == 10


def test_stale_after_three_hours_or_an_uncovered_horizon():
    fc = parse(payload(), FETCHED, SITE.tz)
    assert stale(fc, FETCHED + timedelta(hours=2, minutes=59)) is None
    assert "3.0 h old" in stale(fc, FETCHED + timedelta(hours=3, minutes=1))
    late = parse(payload(), FETCHED + timedelta(hours=23, minutes=30), SITE.tz)
    assert "covers" in stale(late, FETCHED + timedelta(hours=24))
    assert stale(None, FETCHED) == "no forecast"


def test_outlook_uses_a_fresh_forecast_and_degrades_to_yesterday_without_sun():
    fc = parse(payload(), FETCHED, SITE.tz)
    now = FETCHED + timedelta(hours=1)
    good = outlook(fc, now, {})
    assert good.source == "forecast" and len(good.hours) == 24
    assert good.hours[0].t == datetime(2026, 11, 19, 2, 0) and good.hours[0].temp_f == fc.hours[2].temp_f
    assert max(h.sun_wm2 for h in good.hours) == 468.0
    later = now + timedelta(hours=5)
    history = {forecast.hour_key(later - timedelta(hours=h)): 30.0 + h for h in range(26)}
    bad = outlook(fc, later, history)
    assert bad.source == "no_forecast" and "old" in bad.why
    assert all(h.sun_wm2 == 0 for h in bad.hours)
    assert bad.hours[0].temp_f == 30.0 + 23   # an hour ahead repeats the hour 23 h ago
    assert outlook(None, later, {}).hours[0].temp_f is None


def test_fetcher_caches_refreshes_hourly_and_backs_off_on_failure(tmp_path):
    calls, fail = [], [False]

    def fetch(u, timeout):
        calls.append(u)
        if fail[0]:
            raise TimeoutError("timed out")
        return copy.deepcopy(payload())

    path = str(tmp_path / "forecast.json")
    om = OpenMeteo(path, *SITE.location, SITE.tz, fetch=fetch, pool=Inline(), log=lambda m: None)
    t = FETCHED
    assert om.poll(t).fetched == t and len(calls) == 1
    assert "latitude=43.2012" in calls[0] and "timezone=GMT" in calls[0] and "direct_radiation" in calls[0]
    om.poll(t + timedelta(minutes=59))
    assert len(calls) == 1
    fail[0] = True
    assert om.poll(t + timedelta(minutes=61)).fetched == t and om.error.startswith("TimeoutError")
    om.poll(t + timedelta(minutes=65))
    assert len(calls) == 2   # retries every 10 minutes, not every tick
    om.poll(t + timedelta(minutes=72))
    assert len(calls) == 3
    restarted = OpenMeteo(path, *SITE.location, SITE.tz, fetch=fetch, pool=Inline(), log=lambda m: None)
    assert restarted.current.fetched == t   # from the disk cache


def test_a_hung_fetch_never_blocks_poll(tmp_path):
    release = threading.Event()

    def fetch(u, timeout):
        release.wait(5)
        return payload()

    om = OpenMeteo(str(tmp_path / "f.json"), *SITE.location, SITE.tz, fetch=fetch, log=lambda m: None)
    assert om.poll(FETCHED) is None and om.poll(FETCHED + timedelta(minutes=1)) is None
    release.set()
    om._job.result(5)
    assert om.poll(FETCHED + timedelta(minutes=2)).fetched == FETCHED


def test_request_covers_the_horizon_from_any_utc_hour():
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(forecast.url(43.2, -71.6)).query))
    assert q["timezone"] == "GMT"
    assert int(q["forecast_days"]) * 24 - 23 >= forecast.HORIZON_H + 3
