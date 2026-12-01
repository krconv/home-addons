"""The journal: tick and call lines, notices, and the daily /share mirror with its 14-day retention."""
import asyncio
import json
import logging
from datetime import date, timedelta

from src.hvac_controller import notify
from src.hvac_controller.app import MIRROR_DAYS, ControllerApp, RestHttp, prune
from tests.hvac_controller.test_app import NOW, CoreApi, core_api, live_mode  # noqa: F401  (fixtures)


def _app(core_api, tmp_path, opts, clock):
    return ControllerApp(logging.getLogger("t.ctl"), opts, {}, http=RestHttp("tok", core_api),
                         clock=lambda: clock[0], state_dir=str(tmp_path / "data"), share_dir=str(tmp_path / "share"))


def _lines(path):
    return [json.loads(x) for x in open(path)]


def test_every_tick_journals_a_tick_line_and_mirrors_it_per_day(core_api, tmp_path):
    clock = [NOW]
    app = _app(core_api, tmp_path, {}, clock)
    app.load()
    asyncio.run(app.tick())
    clock[0] = NOW + timedelta(days=1)
    asyncio.run(app.tick())
    share = tmp_path / "share"
    files = sorted(p.name for p in share.iterdir())
    assert files == ["journal-2026-11-30.jsonl", "journal-2026-12-01.jsonl"]
    mirrored = _lines(share / files[0]) + _lines(share / files[1])
    assert mirrored == _lines(app.log_path)
    ticks = [j for j in mirrored if j["kind"] == "tick"]
    assert len(ticks) == 2
    t = ticks[0]
    assert t["mode"] == "rules (dry)" and t["want"]["HP"] == [True, 74, "policy.call"]
    assert t["obs"]["RAD_WEST"] == ["heat", 66, None] and t["tier"]["EAST"] == "room"
    assert t["erv"] == ["Medium", None, "unknown"] and t["presence"] == "home"
    assert not any(j["kind"] == "call" for j in mirrored)


def test_prune_keeps_the_last_14_days_and_ignores_other_files(tmp_path):
    today = date(2026, 12, 15)
    for d in range(20):
        (tmp_path / f"journal-{today - timedelta(days=d)}.jsonl").write_text("{}\n")
    (tmp_path / "journal-notes.jsonl").write_text("")
    (tmp_path / "readme.txt").write_text("")
    gone = prune(str(tmp_path), today)
    assert len(gone) == 20 - MIRROR_DAYS and gone[-1] == f"journal-{today - timedelta(days=MIRROR_DAYS)}.jsonl"
    kept = sorted(p.name for p in tmp_path.iterdir() if p.name[8:18].startswith("2026"))
    assert kept[0] == f"journal-{today - timedelta(days=MIRROR_DAYS - 1)}.jsonl" and len(kept) == MIRROR_DAYS
    assert (tmp_path / "journal-notes.jsonl").exists() and (tmp_path / "readme.txt").exists()


def test_a_new_day_prunes_the_mirror(core_api, tmp_path):
    share = tmp_path / "share"
    share.mkdir()
    old = share / f"journal-{NOW.date() - timedelta(days=MIRROR_DAYS)}.jsonl"
    old.write_text("{}\n")
    app = _app(core_api, tmp_path, {}, [NOW])
    app.load()
    asyncio.run(app.tick())
    assert not old.exists()


def test_a_broken_mirror_never_costs_a_tick(core_api, tmp_path, caplog):
    (tmp_path / "share").write_text("not a directory")
    app = _app(core_api, tmp_path, {}, [NOW])
    app.load()
    with caplog.at_level(logging.WARNING):
        asyncio.run(app.tick())
        asyncio.run(app.tick())
    assert caplog.text.count("journal mirror") == 1
    assert CoreApi.posts and _lines(app.log_path)


def test_live_notices_need_the_notify_option_and_go_to_both_phones_when_nobody_is_known_home(core_api, tmp_path,
                                                                                         live_mode, monkeypatch):
    monkeypatch.setattr(notify, "SENSOR_DEBOUNCE_MIN", 0.0)
    app = _app(core_api, tmp_path, {"hvac_controller": {"dry_run": False}}, [NOW])
    app.load()
    asyncio.run(app.tick())
    assert not any("/notify/" in p for p, _ in CoreApi.posts)
    assert all(not j["sent"] for j in _lines(app.log_path) if j["kind"] == "notify")

    CoreApi.posts = []
    app = _app(core_api, tmp_path / "armed", {"hvac_controller": {"dry_run": False, "notify": True}}, [NOW])
    app.load()
    asyncio.run(app.tick())
    sent = [(p, b["data"]["tag"]) for p, b in CoreApi.posts if "/notify/" in p]
    assert sorted(sent) == sorted((f"/api/services/notify/{phone}", key)
                                  for phone in ("mobile_app_kodeys_iphone", "mobile_app_madelyns_iphone")
                                  for key in ("sensor:WEST", "sensor:FIRST", "sensor:BASEMENT"))
    journal = _lines(app.log_path)
    calls = [j for j in journal if j["kind"] == "call"]
    assert len(calls) == len([p for p, _ in CoreApi.posts if p.startswith("/api/services/")])
    asyncio.run(app.tick())
    assert len([p for p, _ in CoreApi.posts if "/notify/" in p]) == 6   # at most once per episode
