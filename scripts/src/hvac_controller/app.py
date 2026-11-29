"""ControllerApp: the controller's only Home Assistant boundary. Tick every 60 s:
read every state once, sense.read, control.step, send (live only), persist, journal, status.
The Open-Meteo forecast is fetched beside the tick on its own worker; a tick takes whatever
forecast is already in hand.

The add-on's dry_run option is the hard gate: with it on (the default) the app is built with a
Reader and a StatusPublisher for its own entities, and no Sender, so nothing it holds can call a
service. With it off, input_select.hvac_controller_mode chooses each tick between Off, Dry run and
Live. Mem and the forecast cache live under shadow/ or live/ by the gate; each tick's journal
lines go to shadow/ unless that tick wrote.

The journal is mirrored, line for line, to /share/hvac-controller/journal-YYYY-MM-DD.jsonl (one
file per local day, the last MIRROR_DAYS kept) so it can be copied off the add-on over Samba or
SSH for tools/hvac_shadow_report.py.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.request
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Awaitable, Callable, Optional, Protocol

from . import control, dashboard, notify, sense
from .forecast import Fetch, OpenMeteo, http_fetch
from .site import SITE, Site
from .types import Band, Mem, Notice, Reading, Step, Switch

TICK_S = 60
TICK_TIMEOUT_S = 45
ALIVE_EVERY = 60
SAMPLE_EVERY_MIN = 15
STATE_DIR = "/data/hvac-controller"
SHARE_DIR = "/share/hvac-controller"
MIRROR_DAYS = 14
SUPERVISOR_CORE_API = "http://supervisor/core/api"

Get = Callable[[str], Awaitable[object]]
Post = Callable[[str, dict], Awaitable[object]]


class Http(Protocol):
    async def get(self, path: str): ...
    async def post(self, path: str, body: dict): ...


class RestHttp:
    """Blocking urllib on a pool of its own, so the shared event loop is never held."""

    def __init__(self, token: str, base_url: str = SUPERVISOR_CORE_API, timeout: float = 10.0):
        self._token, self._base, self._timeout = token, base_url.rstrip("/"), timeout
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="hvac-ctl-http")

    @classmethod
    def from_env(cls) -> "RestHttp":
        token = os.environ.get("SUPERVISOR_TOKEN")
        if not token:
            raise RuntimeError("SUPERVISOR_TOKEN is not set; the add-on needs homeassistant_api: true")
        return cls(token)

    async def get(self, path: str):
        return await asyncio.get_running_loop().run_in_executor(self._pool, self._request, "GET", path, None)

    async def post(self, path: str, body: dict):
        return await asyncio.get_running_loop().run_in_executor(self._pool, self._request, "POST", path, body)

    def _request(self, method: str, path: str, body: Optional[dict]):
        data = None if body is None else json.dumps(body, default=str).encode()
        req = urllib.request.Request(self._base + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self._token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:
            raw = resp.read()
        return json.loads(raw) if raw else None


class Reader:
    def __init__(self, get: Get):
        self._get = get

    async def states(self) -> dict[str, dict]:
        """Every state in one request. A transport error raises and skips the tick."""
        return {s["entity_id"]: s for s in await self._get("/states")}


class StatusPublisher:
    """Writes only the controller's own entities: the status sensor and the flat dashboard
    sensors under its prefix."""

    def __init__(self, post: Post, status: str, prefix: str):
        self._post, self._status, self._prefix = post, status, prefix

    async def publish(self, state: str, attributes: dict) -> None:
        await self._post(f"/states/{self._status}", {"state": state, "attributes": attributes})
        for entity, (s, attrs) in dashboard.sensors(state, attributes, self._prefix).items():
            await self._post(f"/states/{entity}", {"state": s, "attributes": attrs})


class Sender:
    """Live only. A Switch becomes heat mode, then the circuit's hold or call setpoint: the
    thermostats reject both in one call. The boiler gets only its commissioned CH setpoint."""

    def __init__(self, post: Post, site: Site, logger: logging.Logger):
        self._post, self._site, self._logger = post, site, logger
        self.calls: list[tuple[str, dict]] = []   # attempted, for the journal; drained each tick

    async def send(self, s: Switch) -> None:
        t = self._site.thermostats[s.source]
        await self._calls((("climate/set_hvac_mode", {"entity_id": t.entity, "hvac_mode": "heat"}),
                           ("climate/set_temperature", {"entity_id": t.entity, "temperature": t.setpoint(s.on)})))

    async def send_ch(self, value: float) -> None:
        await self._calls((("number/set_value", {"entity_id": self._site.boiler_ch, "value": value}),))

    async def notify(self, n: Notice, to: list[str]) -> None:
        """Best effort and never retried: a phone can't confirm delivery, so a resend could only duplicate."""
        for service in to:
            await self._calls(((service.replace(".", "/", 1),
                                {"title": n.title, "message": n.message, "data": {"tag": n.key}}),))

    async def _calls(self, calls) -> None:
        for service, data in calls:
            self.calls.append((service, data))
            self._logger.info(f"hvac_controller call {service} {data}")
            try:
                await self._post(f"/services/{service}", data)
            except Exception as e:  # the next tick reconciles against what the device shows
                self._logger.warning(f"service call failed: {service} {data}: {e!r}")
                return


def local_now() -> datetime:
    return datetime.now(SITE.tz).replace(tzinfo=None)


class ControllerApp:
    def __init__(self, logger: logging.Logger, addon_config: dict, app_config: dict,
                 http: Optional[Http] = None, clock: Callable[[], datetime] = local_now,
                 state_dir: str = STATE_DIR, site: Site = SITE, forecast_fetch: Optional[Fetch] = None,
                 forecast_pool: Optional[Executor] = None, share_dir: Optional[str] = None):
        """Production passes no `http`: REST to Home Assistant and Open-Meteo over the network, and
        the journal mirror under /share. A caller that injects `http` gets a forecast only if it
        injects `forecast_fetch` too, and a mirror only if it names `share_dir`."""
        opts = addon_config.get("hvac_controller") or {}
        if opts.get("away_lo") is not None or opts.get("away_hi") is not None:
            cur = site.occupancy.away
            away = Band(float(opts.get("away_lo", cur.lo)), float(opts.get("away_hi", cur.hi)))
            site = replace(site, occupancy=replace(site.occupancy, away=away, away_default=False))
        site.validate()
        self.logger, self.clock, self.site = logger, clock, site
        self.live_blocked = old_writer(addon_config)
        self.live_allowed = not bool(opts.get("dry_run", True)) and self.live_blocked is None
        if self.live_blocked:
            logger.warning(f"hvac_controller stays dry: {self.live_blocked}")
        self.push = self.live_allowed and bool(opts.get("notify", False))
        if http is None:
            forecast_fetch = forecast_fetch or http_fetch
            share_dir = share_dir or SHARE_DIR
        self.share_dir = share_dir
        self._mirror_day: Optional[date] = None
        self._mirror_error: Optional[date] = None
        http = http if http is not None else RestHttp.from_env()
        self.reader = Reader(http.get)
        self.publisher = StatusPublisher(http.post, site.status, site.sensors)
        self.sender = Sender(http.post, site, logger) if self.live_allowed else None
        self.root_dir = state_dir
        self.state_dir = os.path.join(state_dir, "live" if self.live_allowed else "shadow")
        self.mem_path = os.path.join(self.state_dir, "mem.json")
        self.log_path = os.path.join(state_dir, "shadow", "journal.jsonl")
        os.makedirs(self.state_dir, exist_ok=True)
        self.forecaster = None if forecast_fetch is None else OpenMeteo(
            os.path.join(self.state_dir, "forecast.json"), *site.location, site.tz, fetch=forecast_fetch,
            pool=forecast_pool, log=logger.warning)
        self.mem = Mem()
        self._task: Optional[asyncio.Task] = None
        self._step = "idle"
        self._ticks = 0
        self._last_sample: Optional[datetime] = None

    async def initialize(self) -> None:
        self.load()
        self._task = asyncio.create_task(self._run(), name="hvac_controller")
        self.logger.info(f"hvac_controller up; live_allowed={self.live_allowed}; state={self.state_dir}")

    def load(self) -> None:
        os.makedirs(self.state_dir, exist_ok=True)
        try:
            with open(self.mem_path) as f:
                self.mem = Mem.from_json(json.load(f))
        except FileNotFoundError:
            self.mem = Mem()
        except (ValueError, TypeError) as e:
            self.logger.warning(f"mem unreadable, starting fresh: {e!r}")
            self.mem = Mem()

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        due = loop.time()
        while True:
            try:
                await asyncio.wait_for(self.tick(), TICK_TIMEOUT_S)
            except asyncio.TimeoutError:
                self.logger.warning(f"hvac_controller tick timed out in step {self._step}")
            except Exception:  # a failed tick never stops the loop or the other apps
                self.logger.exception(f"hvac_controller tick failed in step {self._step}")
            self._ticks += 1
            if self._ticks % ALIVE_EVERY == 0:
                self.logger.info(f"hvac_controller alive: {self._ticks} ticks")
            due += TICK_S
            await asyncio.sleep(max(0.0, due - loop.time()))

    async def tick(self) -> None:
        now = self.clock()
        self._step = "read"
        snap = sense.read(await self.reader.states(), now, self.site)
        self._step = "decide"
        fc = self.forecaster.poll(now) if self.forecaster is not None else None
        out = control.step(snap, self.mem, self.site, self.live_allowed, fc=fc, push=self.push)
        if self.sender is not None and out.live:
            self._step = "send"
            for s in out.switches:
                await self.sender.send(s)
            if out.ch is not None:
                await self.sender.send_ch(out.ch)
        self.mem = out.mem
        self._step = "persist"
        self._save()
        to = notify.recipients(snap.presence.persons, self.site.phones)
        if self.sender is not None and out.push:
            self._step = "notify"
            for n in out.notices:   # after the save that marked them sent: at most once, across restarts too
                await self.sender.notify(n, to)
        self._journal(snap, out, to)
        self._step = "status"
        state, attrs = out.status
        fetch = {"fetch_error": self.forecaster.error if self.forecaster else "no forecast source"}
        control_ = {**attrs["control"], "live_blocked": self.live_blocked}
        await self.publisher.publish(state, {**attrs, "control": control_, "outlook": {**attrs["outlook"], **fetch},
                                             "tick": now.isoformat(timespec="seconds")})
        self._step = "idle"

    def _save(self) -> None:
        tmp = self.mem_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.mem.to_json(), f)
        os.replace(tmp, self.mem_path)

    def _journal(self, snap, out: Step, to: list[str]) -> None:
        """A compact "tick" line every tick. One "intent" line per Switch: what it sets, the rule
        that won, and whether the thermostat (driven by the live baseline while this runs dry)
        shows something else; one per boiler CH reassert; one per lockout, boiler, override,
        foreign-setpoint, presence, forecast or ERV transition; one "notify" per notice and one
        "call" per service call attempted (never in dry run). A "sample" line every
        SAMPLE_EVERY_MIN with the whole status, for the shadow report."""
        t, dry = snap.now.isoformat(timespec="seconds"), not out.live
        lines = [self._tick_line(t, snap, out)]
        for s in out.switches:
            w, obs, spec = out.wants[s.source], snap.tstats[s.source], self.site.thermostats[s.source]
            lines.append({"t": t, "kind": "intent", "dry_run": dry, "circuit": s.source,
                          "entity": spec.entity, "on": s.on, "mode": "heat", "setpoint": spec.setpoint(s.on),
                          "rule": w.rule.value, "why": w.why,
                          "observed": {"mode": obs.mode, "setpoint": obs.setpoint} if obs.available else None,
                          "diverges": not (obs.mode == "heat" and obs.setpoint == spec.setpoint(s.on))})
        if out.ch is not None:
            lines.append({"t": t, "kind": "intent", "dry_run": dry, "entity": self.site.boiler_ch,
                          "value": out.ch, "observed": snap.boiler.ch_f, "rule": "boiler.reassert_ch",
                          "why": f"readback {snap.boiler.ch_f} F, commissioned {out.ch} F"})
        lines += [{**e, "dry_run": dry} for e in out.events]
        lines += [{"t": t, "kind": "notify", "dry_run": dry, "key": n.key, "title": n.title,
                   "message": n.message, "to": to, "sent": out.push} for n in out.notices]
        if self.sender is not None:
            lines += [{"t": t, "kind": "call", "dry_run": dry, "service": sv, "data": d}
                      for sv, d in self.sender.calls]
            self.sender.calls = []
        if self._last_sample is None or (snap.now - self._last_sample).total_seconds() >= SAMPLE_EVERY_MIN * 60:
            self._last_sample = snap.now
            lines.append({"t": t, "kind": "sample", **out.status[1],
                          "observed": {c: {"mode": o.mode, "setpoint": o.setpoint, "reading": o.reading}
                                       for c, o in snap.tstats.items()}})
        text = "".join(json.dumps(line, default=str) + "\n" for line in lines)
        self.log_path = os.path.join(self.root_dir, "shadow" if dry else "live", "journal.jsonl")
        os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
        with open(self.log_path, "a") as f:
            f.write(text)
        self._mirror(snap.now.date(), text)

    def _tick_line(self, t: str, snap, out: Step) -> dict:
        state, attrs = out.status
        air = attrs["erv"]
        return {"t": t, "kind": "tick", "mode": state, "tou": snap.tou,
                "want": {c: [w.on, self.site.thermostats[c].setpoint(w.on), w.rule.value] for c, w in out.wants.items()},
                "obs": {c: [o.mode, o.setpoint, o.action] if o.available else None for c, o in snap.tstats.items()},
                "tier": {z: tz.tier.value if isinstance(tz, Reading) else "blind" for z, tz in snap.temps.items()},
                "floor": attrs["floor_guard"], "presence": attrs["presence"]["state"],
                "outlook": attrs["outlook"]["source"], "erv": [air["intended"], air["actual"], air["agreement"]],
                "compressor": snap.hp.compressor, "burner": snap.boiler.burner,
                "boiler": attrs["boiler"]["power"], "lockout": attrs["heat_pump"]["lockout"]["state"]}

    def _mirror(self, day: date, text: str) -> None:
        """Best effort: a full or missing /share never costs a tick. A new day prunes old files."""
        if self.share_dir is None:
            return
        try:
            os.makedirs(self.share_dir, exist_ok=True)
            if day != self._mirror_day:
                prune(self.share_dir, day)
                self._mirror_day = day
            with open(os.path.join(self.share_dir, f"journal-{day.isoformat()}.jsonl"), "a") as f:
                f.write(text)
        except OSError as e:
            if self._mirror_error != day:
                self.logger.warning(f"journal mirror to {self.share_dir} failed: {e!r}")
                self._mirror_error = day


def old_writer(addon_config: dict) -> Optional[str]:
    """Why live is refused, or None: the old hvac app enabled and not dry writes the same
    thermostats, and two writers fight every tick."""
    on = any(a.get("name") == "hvac" and a.get("enabled", True) for a in addon_config.get("apps", []))
    if on and not (addon_config.get("hvac") or {}).get("dry_run", True):
        return "the hvac app is enabled and live; disable it or set hvac.dry_run"
    return None


def prune(share_dir: str, today: date, keep_days: int = MIRROR_DAYS) -> list[str]:
    """Delete mirror files older than the last keep_days days (today included); return them."""
    cut = today - timedelta(days=keep_days - 1)
    gone = []
    for name in os.listdir(share_dir):
        if not (name.startswith("journal-") and name.endswith(".jsonl")):
            continue
        try:
            d = date.fromisoformat(name[len("journal-"):-len(".jsonl")])
        except ValueError:
            continue
        if d < cut:
            os.remove(os.path.join(share_dir, name))
            gone.append(name)
    return sorted(gone)
