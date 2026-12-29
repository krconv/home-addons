"""ZigbeeWatchdogApp: notices when a Zigbee coordinator stops answering and brings it back.

A wedged coordinator doesn't take Zigbee2MQTT down: the bridge stays "online" and Home
Assistant's connection state stays on, while every command fails with a timeout waiting for the
coordinator (`SRSP - AF - dataRequest after 6000ms`). The fix is the one done by hand: reset the
coordinator's Zigbee chip, then restart that network's Zigbee2MQTT add-on.

Per network the app:

- listens to `<base>/bridge/logging` (Zigbee2MQTT publishes its errors there) and counts the
  errors that mean the coordinator isn't answering;
- when enough land in a short window, probes a few mains-powered switches directly. Any answer
  means the network is busy but alive, so nothing happens;
- otherwise heals: presses the coordinator's "Zigbee Restart" switch, restarts the add-on,
  waits for the bridge to come back, and ignores errors for a settling period;
- also heals a bridge that has said "offline" for a while (Zigbee2MQTT stopped and didn't come
  back on its own).

Heals are capped per hour; past the cap the app stops and tells Kodey's phone instead, since a
restart loop hides a cause a restart can't fix. Each network gets a "Zigbee Network <X>"
problem sensor in Home Assistant. While a network is unhealthy or settling, `degraded(base)` is
true, and the LED and lights apps hold that network's writes and repairs so they don't pile onto
a struggling radio. Widespread switch timeouts hold traffic but never trigger a restart.
Delivery errors name devices, not independent circuits, so they are diagnostics only.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from . import mqtt, zigbee

# Errors that mean the coordinator itself didn't answer (not a device that's out of reach).
COORDINATOR_TIMEOUTS = (
    "SRSP - ",              # no synchronous reply from the coordinator, e.g. AF - dataRequest
    "AREQ - AF - dataConfirm after",
    "znp has not been initialized",
)
# Errors that mean a message never reached a device.
DELIVERY_FAILURES = (
    "MAC_TRANSACTION_OVERFLOW", "MAC_TRANSACTION_EXPIRED", "MAC_NO_ACK", "MAC_CHANNEL_ACCESS_FAILURE",
    "NWK_NO_ROUTE", "BUFFER_FULL", "'TIMEOUT'", "Timeout after",
)
# Names the device in "Publish 'get' 'state' to 'X' failed", "Failed to read state of 'X'", etc.
FAILED_DEVICE = re.compile(r"(?: to| of| configure) '([^']+)'")
ERROR_WINDOW_S = 120
ERRORS_TO_SUSPECT = 5
DEVICE_FAILURE_WINDOW_S = 600
SWITCH_SAMPLE_MAX_AGE_S = 600
OFFLINE_HEAL_S = 180
PROBE_DEVICES = 3
PROBE_TIMEOUT_S = 30
RESET_SETTLE_S = 5
BRIDGE_ONLINE_TIMEOUT_S = 180
SETTLE_S = 300
MAX_HEALS_PER_HOUR = 3
CHECK_INTERVAL_S = 15
NOTIFY_SERVICE = "notify/mobile_app_kodeys_iphone"
# Models whose devices are always powered routers and answer a state read: Inovelli switches.
PROBE_MODELS = {"VZM30-SN", "VZM31-SN", "VZM35-SN", "VZM36"}

Post = Callable[[str, dict], Awaitable[object]]

_instance: "ZigbeeWatchdogApp | None" = None


def degraded(base_topic: str) -> bool:
    """True while the network is unhealthy or settling after a heal; other apps should hold
    non-essential traffic to it. False when the watchdog isn't running."""
    return bool(_instance and _instance.is_degraded(base_topic))


def probe_session(base: str, connection_id: object | None) -> object | None:
    """A delivery hold must allow fresh reads, but not across bridge or MQTT restarts."""
    h = _instance and _instance.health.get(base)
    if not h:
        return connection_id
    if connection_id is None or connection_id is not h.connection_id or not h.can_probe(_instance._clock()):
        return None
    return h.bridge_session


def observe(base: str, session: object, sample: SwitchSample) -> None:
    if not _instance or session is None or probe_session(base, _instance._mqtt.connection_id) is not session:
        return
    h = _instance.health.get(base)
    if h and (not h.sample or h.sample.started <= sample.started):
        h.sample = sample


def is_coordinator_timeout(message: str) -> bool:
    return any(p in message for p in COORDINATOR_TIMEOUTS)


def failed_device(message: str) -> Optional[str]:
    """The device a delivery failure was for, or None if the message isn't one."""
    if not any(p in message for p in DELIVERY_FAILURES):
        return None
    m = FAILED_DEVICE.search(message)
    return m.group(1) if m else None


@dataclass
class Network:
    base_topic: str
    reset_switch: str   # ESPHome switch pulsing the Zigbee chip's reset pin
    addon: str          # Zigbee2MQTT add-on slug
    label: str


def default_networks(base_topics: list[str], repository: str = "2d7b3298") -> list[Network]:
    """zigbee2mqtt-a → switch.zigbee_coordinator_a_zigbee_restart and add-on <repo>_zigbee2mqtt-a."""
    networks = []
    for base in base_topics:
        suffix = base.rsplit("-", 1)[-1] if "-" in base else ""
        if not suffix:
            continue
        networks.append(Network(
            base_topic=base,
            reset_switch=f"switch.zigbee_coordinator_{suffix}_zigbee_restart",
            addon=f"{repository}_{base}",
            label=suffix.upper(),
        ))
    return networks


@dataclass(frozen=True)
class SwitchSample:
    started: float
    total: int
    timed_out: int
    unknown: int

    def widespread(self, now: float) -> bool:
        return (0 <= now - self.started < SWITCH_SAMPLE_MAX_AGE_S
                and self.timed_out >= 2 and self.timed_out * 2 >= self.total)


@dataclass
class Health:
    """One network's state; the decisions are pure so tests can drive them with a fake clock."""

    errors: deque = field(default_factory=deque)
    failing: dict = field(default_factory=dict)  # device name -> last delivery failure
    heals: deque = field(default_factory=deque)
    bridge_online: bool = True
    connection_id: object | None = None
    bridge_session: object | None = None
    sample: SwitchSample | None = None
    offline_since: Optional[float] = None
    settling_until: float = 0.0
    healing: bool = False
    gave_up: bool = False
    last_heal: Optional[float] = None
    last_reason: str = ""

    def error(self, now: float) -> None:
        if now < self.settling_until or self.healing:
            return
        self.errors.append(now)
        self._trim(now)

    def device_failed(self, name: str, now: float) -> None:
        self.failing[name] = now

    def failing_devices(self, now: float) -> int:
        self.failing = {d: t for d, t in self.failing.items() if t >= now - DEVICE_FAILURE_WINDOW_S}
        return len(self.failing)

    def bridge_state(self, online: bool, now: float, connection_id: object | None = None) -> None:
        if not online or not self.bridge_online or self.connection_id is not connection_id:
            self.sample = None
            self.bridge_session = object() if online else None
        self.connection_id = connection_id
        self.bridge_online = online
        self.offline_since = None if online else (self.offline_since or now)

    def _trim(self, now: float) -> None:
        while self.errors and self.errors[0] < now - ERROR_WINDOW_S:
            self.errors.popleft()
        while self.heals and self.heals[0] < now - 3600:
            self.heals.popleft()

    def suspect(self, now: float) -> bool:
        self._trim(now)
        return not self.healing and now >= self.settling_until and len(self.errors) >= ERRORS_TO_SUSPECT

    def offline_too_long(self, now: float) -> bool:
        return (not self.healing and now >= self.settling_until and self.offline_since is not None
                and now - self.offline_since >= OFFLINE_HEAL_S)

    def may_heal(self, now: float) -> bool:
        self._trim(now)
        return len(self.heals) < MAX_HEALS_PER_HOUR

    def struggling(self, now: float) -> bool:
        return self.sample is not None and self.sample.widespread(now)

    def can_probe(self, now: float) -> bool:
        return (self.bridge_online and not self.gave_up and not self.healing
                and now >= self.settling_until and not self.suspect(now))

    def degraded(self, now: float) -> bool:
        return not self.can_probe(now) or self.struggling(now)

    def healed(self, now: float, reason: str) -> None:
        self.heals.append(now)
        self.last_heal, self.last_reason = now, reason
        self.errors.clear()
        self.settling_until = now + SETTLE_S


class ZigbeeWatchdogApp:
    def __init__(self, logger: logging.Logger, addon_config: dict, app_config: dict,
                 post: Optional[Post] = None, clock: Callable[[], float] = time.monotonic,
                 watch: bool = True):
        self.logger = logger
        self._addon_config = addon_config
        self._post = post
        self._clock = clock
        self._mqtt = mqtt.MqttClient(logger, addon_config)
        self._zigbee = zigbee.ZigBeeClient(logger, addon_config)
        options = addon_config.get("zigbee_watchdog") or {}
        self.networks = [Network(**n) for n in options.get("networks", [])] or default_networks(
            addon_config.get("zigbee_base_topics", []))
        self.health = {n.base_topic: Health() for n in self.networks}
        self._watch = watch
        self._tasks: list[asyncio.Task] = []

    async def initialize(self) -> None:
        global _instance
        if self._post is None:
            from .hvac_controller.app import RestHttp
            self._post = RestHttp.from_env().post
        await self._mqtt.initialize()
        try:
            await self._zigbee.initialize()
        except Exception as e:  # a bridge that is down at startup is what this app is for
            self.logger.warning(f"Zigbee device list unavailable, probes will fail until it loads: {e}")
        for n in self.networks:
            self._mqtt.subscribe(f"{n.base_topic}/bridge/logging", self._on_logging(n))
            self._mqtt.subscribe(f"{n.base_topic}/bridge/state", self._on_bridge_state(n))
            self._publish_discovery(n)
            self._publish_state(n)
        _instance = self
        if self._watch:
            self._tasks.append(asyncio.create_task(self._watch_forever()))
        self.logger.info(f"Watching Zigbee networks: {', '.join(n.base_topic for n in self.networks)}")

    def is_degraded(self, base_topic: str) -> bool:
        h = self.health.get(base_topic)
        return bool(h and h.degraded(self._clock()))

    # Inputs.

    def _on_logging(self, n: Network):
        def callback(topic: str, payload: str) -> None:
            try:
                entry = json.loads(payload)
            except (TypeError, ValueError):
                return
            if entry.get("level") != "error":
                return
            message = str(entry.get("message", ""))
            if is_coordinator_timeout(message):
                self.health[n.base_topic].error(self._clock())
            elif device := failed_device(message):
                self.health[n.base_topic].device_failed(device, self._clock())
        return callback

    def _on_bridge_state(self, n: Network):
        def callback(topic: str, payload: str) -> None:
            try:
                state = json.loads(payload).get("state")
            except (TypeError, ValueError, AttributeError):
                state = payload.strip()
            self.health[n.base_topic].bridge_state(state == "online", self._clock(), self._mqtt.connection_id)
        return callback

    # Loop.

    async def _watch_forever(self) -> None:
        while True:
            await asyncio.sleep(CHECK_INTERVAL_S)
            for n in self.networks:
                try:
                    await self.check(n)
                except Exception as e:  # one network's trouble mustn't stop the other's watch
                    self.logger.error(f"Zigbee watchdog check of {n.base_topic} failed: {e}")

    async def check(self, n: Network) -> None:
        h, now = self.health[n.base_topic], self._clock()
        if h.offline_too_long(now):
            await self._heal(n, "bridge offline for over 3 minutes")
        elif h.suspect(now):
            errors = len(h.errors)
            if await self._probe(n):
                self.logger.warning(
                    f"{n.base_topic}: {errors} coordinator timeouts in {ERROR_WINDOW_S}s but switches "
                    "still answer; leaving it alone")
                h.errors.clear()
            else:
                await self._heal(n, f"{errors} coordinator timeouts in {ERROR_WINDOW_S // 60} minutes "
                                    "and no switch answered")
        elif h.bridge_online and not h.errors:
            h.gave_up = False
        self._publish_state(n)

    async def _probe(self, n: Network) -> bool:
        devices = [d for d in getattr(self._zigbee, "_devices_by_ieee", {}).values()
                   if d.base_topic == n.base_topic and d.model_id in PROBE_MODELS][:PROBE_DEVICES]
        if not devices:
            return False
        answers = await asyncio.gather(*(self._zigbee.is_device_responsive(d, timeout=PROBE_TIMEOUT_S)
                                         for d in devices))
        return any(answers)

    async def _heal(self, n: Network, reason: str) -> None:
        h, now = self.health[n.base_topic], self._clock()
        if not h.may_heal(now):
            if not h.gave_up:
                h.gave_up = True
                self.logger.error(f"{n.base_topic}: needs a restart ({reason}) but already restarted "
                                  f"{MAX_HEALS_PER_HOUR} times this hour; leaving it to Kodey")
                await self._notify(f"Zigbee network {n.label} is down",
                                   f"{reason}. It was already restarted {MAX_HEALS_PER_HOUR} times in the "
                                   "last hour, so the watchdog stopped; it needs a look.")
            return
        h.gave_up = False
        h.healing = True
        self._publish_state(n)
        self.logger.warning(f"{n.base_topic}: healing ({reason}): resetting coordinator and restarting "
                            f"{n.addon}")
        try:
            await self._call("switch/turn_on", {"entity_id": n.reset_switch})
            await asyncio.sleep(RESET_SETTLE_S)
            h.bridge_state(False, self._clock())
            await self._call("hassio/addon_restart", {"addon": n.addon})
            back = await self._wait_online(h)
            self.logger.warning(f"{n.base_topic}: bridge {'back online' if back else 'still offline'} "
                                "after restart")
        finally:
            h.healing = False
            h.healed(self._clock(), reason)
        await self._notify(f"Zigbee network {n.label} restarted",
                           f"{reason}. Reset the coordinator and restarted Zigbee2MQTT.")

    async def _wait_online(self, h: Health) -> bool:
        deadline = self._clock() + BRIDGE_ONLINE_TIMEOUT_S
        while self._clock() < deadline:
            if h.bridge_online:
                return True
            await asyncio.sleep(2)
        return h.bridge_online

    async def _call(self, service: str, data: dict) -> None:
        await self._post(f"/services/{service}", data)

    async def _notify(self, title: str, message: str) -> None:
        try:
            await self._call(NOTIFY_SERVICE, {"title": title, "message": message,
                                              "data": {"tag": "zigbee_watchdog"}})
        except Exception as e:  # a missed notification must not stop the watch
            self.logger.warning(f"Zigbee watchdog notification failed: {e}")

    # Home Assistant entities.

    def _state_topic(self, n: Network) -> str:
        return f"scripts/zigbee_watchdog/{n.base_topic}"

    def _publish_discovery(self, n: Network) -> None:
        uid = f"scripts_zigbee_watchdog_{n.base_topic.replace('-', '_')}"
        self._mqtt.publish(f"homeassistant/binary_sensor/{uid}/config", {
            "name": f"Zigbee Network {n.label}",
            "unique_id": uid,
            "device_class": "problem",
            "state_topic": self._state_topic(n),
            "value_template": "{{ 'ON' if value_json.problem else 'OFF' }}",
            "json_attributes_topic": self._state_topic(n),
            "device": {"identifiers": ["scripts_zigbee_watchdog"], "name": "Zigbee Watchdog",
                       "manufacturer": "Scripts"},
        }, retain=True)

    def _publish_state(self, n: Network) -> None:
        h, now = self.health[n.base_topic], self._clock()
        h._trim(now)
        sample = h.sample
        self._mqtt.publish(self._state_topic(n), {
            "problem": (h.healing or h.gave_up or not h.bridge_online or len(h.errors) >= ERRORS_TO_SUSPECT
                        or h.struggling(now)),
            "status": ("healing" if h.healing else "gave up" if h.gave_up else
                       "offline" if not h.bridge_online else
                       "settling" if now < h.settling_until else
                       "suspect" if len(h.errors) >= ERRORS_TO_SUSPECT else
                       "devices unreachable" if h.struggling(now) else "ok"),
            "coordinator_timeouts_2m": len(h.errors),
            "devices_failing_10m": h.failing_devices(now),
            "circuits": sample.total if sample else None,
            "circuits_timed_out": sample.timed_out if sample else None,
            "circuits_unknown": sample.unknown if sample else None,
            "sample_age_s": round(now - sample.started) if sample else None,
            "restarts_last_hour": len(h.heals),
            "last_restart_reason": h.last_reason or None,
            "last_restart_minutes_ago": None if h.last_heal is None else round((now - h.last_heal) / 60),
        }, retain=True)
