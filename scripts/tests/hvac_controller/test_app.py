import asyncio
import json
import logging
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.hvac_controller import app as controller_app
from src.hvac_controller import notify
from src.hvac_controller.app import ControllerApp, RestHttp

NOW = datetime(2026, 11, 30, 10, 0)
ISO = "2026-11-30T15:00:00+00:00"


def _st(entity, state, **attrs):
    return {"entity_id": entity, "state": state, "attributes": attrs,
            "last_changed": "2026-11-30T05:00:00+00:00", "last_updated": ISO, "last_reported": ISO}


class CoreApi(BaseHTTPRequestHandler):
    states = [
        _st("climate.east_wing", "heat", temperature=68, current_temperature=67),
        _st("climate.west_wing", "heat", temperature=66, current_temperature=66),
        _st("climate.first_floor", "heat", temperature=68, current_temperature=68),
        _st("climate.basement", "heat", temperature=68, current_temperature=68),
        _st("sensor.main_bedroom_eye_level_temperature", "65.1"),
        _st("sensor.unitil_time_of_use_band", "Mid-peak"),
    ]
    posts: list = []

    def do_GET(self):
        self._reply(200 if self.path == "/api/states" else 404, self.states)

    def do_POST(self):
        self.posts.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
        self._reply(200, [])

    def _reply(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


@pytest.fixture
def live_mode(monkeypatch):
    monkeypatch.setattr(CoreApi, "states", CoreApi.states + [_st("input_select.hvac_controller_mode", "Live")])


@pytest.fixture
def core_api():
    server = ThreadingHTTPServer(("127.0.0.1", 0), CoreApi)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    CoreApi.posts = []
    yield f"http://127.0.0.1:{server.server_port}/api"
    server.shutdown()


def _status(posts):
    return [b for p, b in posts if p == "/api/states/sensor.hvac_controller_status"][-1]


def _app(core_api, tmp_path, opts):
    return ControllerApp(logging.getLogger("t.ctl"), opts, {}, http=RestHttp("tok", core_api),
                         clock=lambda: NOW, state_dir=str(tmp_path))


def test_dry_run_is_the_default_and_posts_only_its_status_over_rest(core_api, tmp_path, monkeypatch):
    monkeypatch.setattr(notify, "SENSOR_DEBOUNCE_MIN", 0.0)
    app = _app(core_api, tmp_path, {})
    app.load()
    asyncio.run(app.tick())
    paths = [p for p, _ in CoreApi.posts]
    assert not app.live_allowed and paths[0] == "/api/states/sensor.hvac_controller_status"
    assert len(paths) == 16 and all(p.startswith("/api/states/sensor.hvac_controller_") for p in paths)
    status = CoreApi.posts[0][1]
    assert status["state"] == "rules (dry)"
    assert status["attributes"]["circuits"]["HP"]["rule"] == "policy.call"   # main bedroom 65.1
    journal = [json.loads(line) for line in open(app.log_path)]
    assert {j["kind"] for j in journal} == {"tick", "intent", "sample", "presence", "forecast", "erv", "notify"}
    notices = [j for j in journal if j["kind"] == "notify"]
    assert {j["key"] for j in notices} == {"sensor:WEST", "sensor:FIRST", "sensor:BASEMENT"}   # only the main bedroom reports
    assert not any(j["sent"] for j in notices)
    assert app.log_path.startswith(str(tmp_path / "shadow"))


def test_live_sends_mode_then_setpoint(core_api, tmp_path, live_mode):
    app = _app(core_api, tmp_path, {"hvac_controller": {"dry_run": False}})
    app.load()
    asyncio.run(app.tick())
    assert app.log_path.startswith(str(tmp_path / "live"))
    sent = [(p, b) for p, b in CoreApi.posts if p.startswith("/api/services/")]
    first = [x for x in sent if x[1]["entity_id"] == "climate.first_floor"]
    assert first == [("/api/services/climate/set_hvac_mode", {"entity_id": "climate.first_floor", "hvac_mode": "heat"}),
                     ("/api/services/climate/set_temperature", {"entity_id": "climate.first_floor", "temperature": 62})]
    assert all(b.get("hvac_mode", "heat") == "heat" for _, b in sent)


def test_tick_errors_are_logged_and_the_loop_keeps_going(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(controller_app, "TICK_S", 0.01)
    app = ControllerApp(logging.getLogger("t.ctl"), {}, {}, http=RestHttp("tok", "http://127.0.0.1:9/api", 0.5),
                        clock=lambda: NOW, state_dir=str(tmp_path))

    async def run():
        await app.initialize()
        await asyncio.sleep(0.2)
        assert not app._task.done()
        app._task.cancel()

    with caplog.at_level(logging.ERROR):
        asyncio.run(run())
    assert "hvac_controller tick failed in step read" in caplog.text


def test_forecast_is_fetched_beside_the_tick_and_cached(core_api, tmp_path):
    from tests.hvac_controller.test_forecast import Inline, payload
    fetched = []

    def fetch(u, timeout):
        fetched.append(u)
        return payload()

    clock = datetime(2026, 11, 19, 3, 0)
    app = ControllerApp(logging.getLogger("t.ctl"), {}, {}, http=RestHttp("tok", core_api), clock=lambda: clock,
                        state_dir=str(tmp_path), forecast_fetch=fetch, forecast_pool=Inline())
    app.load()
    asyncio.run(app.tick())
    outlook = _status(CoreApi.posts)["attributes"]["outlook"]
    assert outlook["source"] == "forecast" and outlook["fetch_error"] is None and len(fetched) == 1
    assert (tmp_path / "shadow" / "forecast.json").exists()
    assert ControllerApp(logging.getLogger("t.ctl"), {}, {}, http=RestHttp("tok", core_api),
                         state_dir=str(tmp_path)).forecaster is None


def test_away_band_options_replace_the_default_and_cannot_go_under_65(core_api, tmp_path):
    app = _app(core_api, tmp_path, {"hvac_controller": {"away_lo": 66, "away_hi": 68}})
    app.load()
    asyncio.run(app.tick())
    assert _status(CoreApi.posts)["attributes"]["presence"]["away_band"] == {"lo": 66.0, "hi": 68.0, "default": False}
    with pytest.raises(ValueError, match="under 65"):
        _app(core_api, tmp_path, {"hvac_controller": {"away_lo": 63}})


LIVE_OK = {"hvac_controller": {"dry_run": False}}


@pytest.mark.parametrize("opts, writes, state, blocked", [
    ({}, False, "rules (dry, live not allowed)", False),
    (LIVE_OK, True, "rules", False),
    (LIVE_OK | {"apps": [{"name": "hvac", "enabled": True}], "hvac": {"dry_run": False}},
     False, "rules (dry, live not allowed)", True),
    (LIVE_OK | {"apps": [{"name": "hvac", "enabled": False}], "hvac": {"dry_run": False}}, True, "rules", False),
    (LIVE_OK | {"apps": [{"name": "hvac", "enabled": True}], "hvac": {"dry_run": True}}, True, "rules", False),
])
def test_live_mode_writes_only_when_the_option_permits_and_the_old_app_is_not_writing(
        core_api, tmp_path, live_mode, opts, writes, state, blocked):
    app = _app(core_api, tmp_path, opts)
    app.load()
    asyncio.run(app.tick())
    assert any(p.startswith("/api/services/") for p, _ in CoreApi.posts) is writes
    status = _status(CoreApi.posts)
    assert status["state"] == state
    assert (status["attributes"]["control"]["live_blocked"] is not None) is blocked
    assert app.log_path.startswith(str(tmp_path / ("live" if writes else "shadow")))


def test_dry_run_mode_journals_to_shadow_even_when_live_is_allowed(core_api, tmp_path):
    app = _app(core_api, tmp_path, {"hvac_controller": {"dry_run": False}})
    app.load()
    asyncio.run(app.tick())
    assert not any(p.startswith("/api/services/") for p, _ in CoreApi.posts)
    assert app.log_path.startswith(str(tmp_path / "shadow")) and app.mem_path.startswith(str(tmp_path / "live"))
