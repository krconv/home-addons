"""LedsApp: owns the LED bar on every Inovelli Blue switch.

Two layers decide what each bar shows:

- The house setting: a Home Assistant light ("Switch LED Bars") made with MQTT discovery, with
  on/off, brightness, a color and an effect dropdown. Its retained state topic is the app's
  memory, so a restart picks it back up. Off turns the bars dark.
- Requests: other apps (or anything on MQTT) ask for a look on some rooms or switches, with a
  priority, e.g. the lights app showing an unhealthy room in red. On each switch the
  highest-priority request wins; with none, the house setting shows. Releasing a request puts
  those switches back. Send a request to `scripts/leds/request/<id>` (empty payload releases
  it) or call `LedsApp.request()` / `LedsApp.release()` in-process. A request can take one LED
  instead of the bar; it shows over the bar unless the bar's request outranks it.

A look is drawn with two of the switch's own features:

- The indicator: the bar that shows the dim level. Its color and brightness are parameters
  (P95-P98 for the whole bar, P60-P93 per LED, P259 one LED with the load off), stored in the
  switch, so they follow the load's level and on/off, survive a power cut, and never flash. A
  steady color uses only this. A timed sequence (christmas) changes the indicator's color every
  few seconds; a ticker reconciles at each step.
- A notification (`led_effect`): an animation that covers the whole bar. Only animated effects
  use it, on top of an indicator in the same color, so the switch never shows another color
  when it briefly drops the animation to show a level change.

The reconcile loop writes only what differs from what each switch last reported (or was just
sent), restarts from the top on every change, and runs every 10 minutes to put back anything
that drifted. What many switches on a network need alike goes to a Zigbee group the app owns
on each network (leds_all, leds_even, leds_odd); the rest goes to each switch, all its keys in
one message.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field, replace
from typing import Callable

from . import mqtt, zigbee, zigbee_watchdog

TOPIC = "scripts/leds"
DISCOVERY_TOPIC = "homeassistant/light/scripts_led_bars/config"
STATE_FILE = "/data/leds/notifications.json"
INDICATOR_FILE = "/data/leds/indicator.json"
LED_MODELS = {"VZM30-SN", "VZM31-SN", "VZM35-SN", "VZM36"}
LEDS_PER_BAR = 7
PACE_S = 0.06  # between unicast messages on one network
# Group messages are broadcasts, and the coordinator's broadcast table is small.
GROUP_PACE_S = 1.0
# shortcut: fixed cap to keep a write in one Zigbee frame, raise it if Zigbee2MQTT logs show
# bigger writes fragmenting fine, lower it if writes fail as too large.
MAX_KEYS_PER_WRITE = 8
# A group send must save at least this many unicast writes to be worth a broadcast.
GROUP_MIN = 3
# The app's groups on each network, in the order a reconcile tries them.
GROUPS = ("leds_all", "leds_even", "leds_odd")
GROUP_OPTIONS = {"homeassistant": {"light": {"enabled_by_default": False}}}
DEBOUNCE_S = 0.5
REJOIN_SETTLE_S = 5
RESYNC_S = 600
SEQUENCE_MARGIN_S = 0.02
# Inovelli's "until cleared" notification duration.
FOREVER = 255
# Inovelli's color scale: 0 red, 21 orange, 42 yellow, 85 green, 127 cyan, 170 blue,
# 212 purple, 234 pink, 255 white.
RED, GREEN, BLUE, WHITE = 0, 85, 170, 255
# Per-LED parameter values that mean "use the whole-bar parameter".
SYNC_COLOR, SYNC_INTENSITY = 255, 101

# Inovelli's factory indicator, used as the defaults for a look's color and level.
FACTORY_COLOR, FACTORY_ON_INTENSITY, FACTORY_OFF_INTENSITY = BLUE, 33, 1

# Animations the switch firmware runs itself (Zigbee2MQTT led_effect names). "solid" isn't an
# animation: it's the indicator in the chosen color, following the load's level.
ANIMATIONS = [
    "pulse", "chase", "slow_chase", "fast_chase", "aurora", "open_close", "small_to_big",
    "slow_blink", "medium_blink", "fast_blink", "slow_falling", "medium_falling", "fast_falling",
    "slow_rising", "medium_rising", "fast_rising", "slow_siren", "fast_siren",
]
# Timed sequences: (seconds per step, the indicator color of each step). Every switch shows the
# same step at once; only the bar's color changes between steps.
SEQUENCES = {
    "christmas": (10.0, (RED, GREEN)),
}
# The indicator keys a sequence step changes.
STEP_KEYS = frozenset({"ledColorWhenOn", "ledColorWhenOff"})
EFFECTS = ["solid"] + ANIMATIONS + list(SEQUENCES)
# The animations that also exist as single-LED effects (Zigbee2MQTT individual_led_effect).
LED_ANIMATIONS = ["pulse", "chase", "aurora", "fast_blink", "slow_blink"]
# onOffLedMode "One" also shrinks the bar to one LED while the load is on, so keep it on "All"
# and turn LEDs 2-7 off for the load-off state one by one instead.
ALL_LEDS = "All"
REQUEST_FIELDS = {"rooms", "switches", "led", "effect", "color", "level", "priority", "expires_s"}

_instance: "LedsApp | None" = None


def instance() -> "LedsApp | None":
    """The running LedsApp, for other apps in this add-on to send requests to."""
    return _instance


@dataclass(frozen=True)
class Look:
    """What one bar should show.

    kind: off (bars dark) or bar. effect: "solid" or an animation. level: brightness 1-100.
    steps: for a timed sequence, the colors the indicator cycles through, step_s seconds each;
    color is the first step.
    """

    kind: str = "off"
    effect: str = "solid"
    color: int = FACTORY_COLOR
    level: int = FACTORY_ON_INTENSITY
    steps: tuple[int, ...] = ()
    step_s: float = 0.0

    def color_at(self, elapsed: float) -> int:
        """The color `elapsed` seconds into a sequence (the color, for anything else)."""
        if not self.steps:
            return self.color
        return self.steps[int(elapsed / self.step_s) % len(self.steps)]


OFF = Look()


@dataclass(frozen=True)
class SwitchLook:
    """What one switch should show: the bar, with single LEDs (n, look) drawn over it."""

    bar: Look = OFF
    leds: tuple[tuple[int, Look], ...] = ()


# An animation: (effect, color, level).
Effect = tuple[str, int, int]
# The bar's notification on a switch, or None for no notification.
Notification = Effect | None
# An indicator parameter value: a number, or an enum name such as onOffLedMode's.
Value = int | str


@dataclass(frozen=True)
class Notifications:
    """The notifications on one switch: the bar's and single LEDs' (n, effect), sorted by n."""

    bar: Notification = None
    leds: tuple[tuple[int, Effect], ...] = ()

    def to_json(self) -> dict:
        return {"bar": self.bar, "leds": {str(n): e for n, e in self.leds}}

    @classmethod
    def from_json(cls, value) -> "Notifications":
        # Older versions saved just the bar's notification: a list or null.
        if value is None or isinstance(value, list):
            return cls(tuple(value) if value else None)
        bar = value.get("bar")
        leds = sorted((int(n), tuple(e)) for n, e in (value.get("leds") or {}).items())
        return cls(tuple(bar) if bar else None, tuple(leds))


def look_for(effect: str, color: int, level: int) -> Look:
    if effect == "off":
        return OFF
    if effect in SEQUENCES:
        step_s, steps = SEQUENCES[effect]
        return Look("bar", "solid", steps[0], level, steps, step_s)
    if effect != "solid" and effect not in ANIMATIONS:
        raise ValueError(f"unknown effect {effect!r}")
    return Look("bar", effect, color, level)


def inovelli_color(hue: float, saturation: float) -> int:
    """Home Assistant hue/saturation to Inovelli's scale (0 red ... 254, 255 white)."""
    if saturation < 20:
        return WHITE
    return round((hue % 360) / 360 * 254)


def parse_color(value) -> int:
    """A color as an Inovelli 0-255 number or a Home Assistant {"h": 0-360, "s": 0-100}."""
    if isinstance(value, dict):
        return inovelli_color(float(value["h"]), float(value.get("s", 100)))
    return max(0, min(255, int(value)))


def indicator(look: Look, elapsed: float = 0.0) -> dict[str, Value]:
    """The indicator parameters (Zigbee2MQTT keys) that draw `look`; a sequence shows the step
    `elapsed` seconds in."""
    if look.kind == "off":
        color, on, off = FACTORY_COLOR, 0, 0
    else:
        color = look.color_at(elapsed)
        on, off = look.level, min(look.level, FACTORY_OFF_INTENSITY)
    params: dict[str, Value] = {
        "ledColorWhenOn": color, "ledColorWhenOff": color,
        "ledIntensityWhenOn": on, "ledIntensityWhenOff": off,
        "onOffLedMode": ALL_LEDS,
    }
    for n in range(1, LEDS_PER_BAR + 1):
        params[f"defaultLed{n}ColorWhenOn"] = SYNC_COLOR
        params[f"defaultLed{n}ColorWhenOff"] = SYNC_COLOR
        params[f"defaultLed{n}IntensityWhenOn"] = SYNC_INTENSITY
        # With the load off only the bottom LED shows; with it on, the whole bar.
        params[f"defaultLed{n}IntensityWhenOff"] = SYNC_INTENSITY if n == 1 else 0
    return params


def notification(look: Look) -> Notification:
    """The animation `look` runs, or None."""
    if look.kind == "off" or look.effect == "solid":
        return None
    return (look.effect, look.color, look.level)


def switch_indicator(look: SwitchLook, elapsed: float = 0.0) -> dict[str, Value]:
    """`indicator()` for the bar, with each single LED's color and level shown whether the
    load is on or off."""
    params = indicator(look.bar, elapsed)
    lit = {n for n, _ in look.leds}
    for state in ("On", "Off") if lit else ():
        # A bar intensity of 0 turns off every LED, single ones too. Keep the bar at 1 and
        # turn the other LEDs off one by one instead.
        if params[f"ledIntensityWhen{state}"] == 0:
            params[f"ledIntensityWhen{state}"] = 1
            for n in set(range(1, LEDS_PER_BAR + 1)) - lit:
                params[f"defaultLed{n}IntensityWhen{state}"] = 0
    for n, led in look.leds:
        params[f"defaultLed{n}ColorWhenOn"] = params[f"defaultLed{n}ColorWhenOff"] = led.color
        params[f"defaultLed{n}IntensityWhenOn"] = led.level
        params[f"defaultLed{n}IntensityWhenOff"] = led.level
    return params


def switch_notifications(look: SwitchLook) -> Notifications:
    return Notifications(
        notification(look.bar),
        tuple((n, (led.effect, led.color, led.level)) for n, led in look.leds
              if led.effect != "solid"),
    )


def notification_payloads(want: Notification, had: Notification | str) -> list[dict]:
    """Commands that take a bar from notification `had` to `want`. `had` is "unknown" when the
    app doesn't know what's on the switch (first run): then everything, single LEDs too, is
    cleared first."""
    if want == had:
        return []
    payloads = []
    if want is None or had == "unknown":
        payloads.append({"led_effect": _clear()})
    if had == "unknown":
        payloads += [{"individual_led_effect": {"led": str(n), **_clear()}}
                     for n in range(1, LEDS_PER_BAR + 1)]
    if want is not None:
        effect, color, level = want
        payloads.append({"led_effect": {"effect": effect, "color": color, "level": level,
                                        "duration": FOREVER}})
    return payloads


def led_payload(n: int, want: Effect | None) -> dict:
    """The command that puts effect `want` (None: clears it) on LED `n`."""
    if want is None:
        return {"individual_led_effect": {"led": str(n), **_clear()}}
    effect, color, level = want
    return {"individual_led_effect": {"led": str(n), "effect": effect, "color": color,
                                      "level": level, "duration": FOREVER}}


def _clear() -> dict:
    return {"effect": "clear_effect", "color": 0, "level": 0, "duration": 0}


@dataclass
class Setting:
    """The house setting, as the Home Assistant light holds it."""

    on: bool = False
    effect: str = "solid"
    hue: float = 0.0  # Home Assistant hs color: hue 0-360, saturation 0-100
    saturation: float = 100.0
    brightness: int = 100  # 1-100

    def look(self) -> Look:
        if not self.on:
            return OFF
        return look_for(self.effect, inovelli_color(self.hue, self.saturation), self.brightness)

    def state_payload(self) -> dict:
        return {
            "state": "ON" if self.on else "OFF",
            "brightness": self.brightness,
            "color_mode": "hs",
            "color": {"h": self.hue, "s": self.saturation},
            "effect": self.effect,
        }

    def merge(self, command: dict) -> "Setting":
        s = replace(self)
        if "state" in command:
            s.on = str(command["state"]).upper() == "ON"
        if "brightness" in command:
            s.brightness = max(1, min(100, int(command["brightness"])))
        if isinstance(command.get("color"), dict) and "h" in command["color"]:
            s.hue = float(command["color"]["h"])
            s.saturation = float(command["color"].get("s", 100))
        if command.get("effect") in EFFECTS:
            s.effect = command["effect"]
        return s


@dataclass
class Request:
    """A look asked for on some rooms and/or switches. No targets means every switch."""

    id: str
    look: Look
    rooms: frozenset[str] = frozenset()  # lower-case room names
    switches: frozenset[str] = frozenset()  # Zigbee2MQTT friendly names
    priority: int = 50
    expires_at: float | None = None  # time.monotonic()
    led: int | None = None  # one LED, 1 (bottom) to 7 (top), instead of the whole bar

    @classmethod
    def parse(cls, request_id: str, data: dict, now: float) -> "Request":
        """From the MQTT/in-process form:
        {"rooms": ["Kitchen"], "switches": ["Nook Switch"], "led": 7, "effect": "pulse",
         "color": 0 or {"h": 0, "s": 100}, "level": 100, "priority": 50, "expires_s": 600}
        effect may be "solid", an animation, a sequence or "off" (bars dark); with `led`, only
        "solid" or one of LED_ANIMATIONS.
        """
        unknown = set(data) - REQUEST_FIELDS
        if unknown:
            raise ValueError(f"unknown fields {sorted(unknown)}")
        effect = str(data.get("effect", "solid"))
        led = data.get("led")
        if led is not None:
            if isinstance(led, bool) or not isinstance(led, int) or not 1 <= led <= LEDS_PER_BAR:
                raise ValueError(f"led must be 1-{LEDS_PER_BAR}, got {led!r}")
            if effect != "solid" and effect not in LED_ANIMATIONS:
                raise ValueError(f"effect {effect!r} can't be shown on one LED")
        look = look_for(
            effect,
            parse_color(data.get("color", RED)),
            max(1, min(100, int(data.get("level", 100)))),
        )
        expires_s = data.get("expires_s")
        return cls(
            id=request_id,
            look=look,
            rooms=frozenset(str(r).lower() for r in data.get("rooms", [])),
            switches=frozenset(str(s) for s in data.get("switches", [])),
            priority=int(data.get("priority", 50)),
            expires_at=None if expires_s is None else now + float(expires_s),
            led=led,
        )

    def targets(self, device: zigbee.ZigBeeDevice) -> bool:
        if not self.rooms and not self.switches:
            return True
        return device.friendly_name in self.switches or room_of(device) in self.rooms

    def summary(self) -> dict:
        return {
            "rooms": sorted(self.rooms), "switches": sorted(self.switches), "led": self.led,
            "priority": self.priority, "look": self.look.__dict__,
        }


def _bar(had: Notifications | str) -> Notification | str:
    return had if had == "unknown" else had.bar


def room_of(device: zigbee.ZigBeeDevice) -> str:
    """Switches are named "<Room> Switch [letter]"; the room is what comes before "Switch"."""
    name = device.friendly_name
    head, sep, _ = name.partition(" Switch")
    return (head if sep else name).strip().lower()


def desired_groups(switches: list[zigbee.ZigBeeDevice]) -> dict[tuple[str, str], frozenset[str]]:
    """The members (IEEEs) each app-owned group should have, by (base topic, group name).
    Even/odd is the switch's index in `switches`. Every network with switches gets all three,
    empty if no switch belongs."""
    members: dict[tuple[str, str], set[str]] = {}
    for d in switches:
        for name in GROUPS:
            members.setdefault((d.base_topic, name), set())
    for i, d in enumerate(switches):
        members[(d.base_topic, "leds_all")].add(d.ieee_address)
        members[(d.base_topic, "leds_even" if i % 2 == 0 else "leds_odd")].add(d.ieee_address)
    return {key: frozenset(v) for key, v in members.items()}


def chunks(params: dict) -> list[dict]:
    items = list(params.items())
    return [dict(items[i:i + MAX_KEYS_PER_WRITE]) for i in range(0, len(items), MAX_KEYS_PER_WRITE)]


@dataclass
class Message:
    """One MQTT message of a reconcile, and what sending it does to the app's bookkeeping."""

    topic: str
    payload: dict
    group: bool
    applied: Callable[[], None] = lambda: None
    touched: frozenset[str] = frozenset()  # switches (IEEEs) whose bar this changes
    step: bool = False  # only a sequence step: keep it out of the log and the saved file


@dataclass
class Plan:
    """What one switch should get in this reconcile; group sends remove from it."""

    device: zigbee.ZigBeeDevice
    target: dict[str, Value]
    needs: dict[str, Value]  # indicator keys still to send
    stepping: bool  # its bar shows a sequence
    want: Notifications
    had: Notifications | str
    notify: bool  # its bar notification still to send
    bar_cleared: bool = False  # a bar clear_effect goes to it in this reconcile
    reading: set[str] = field(default_factory=set)  # keys it reports in this reconcile


@dataclass
class LedsApp:
    logger: logging.Logger
    addon_config: dict
    app_config: dict
    setting: Setting = field(default_factory=Setting)
    requests: dict[str, Request] = field(default_factory=dict)
    # Indicator values sent since the last resync, by IEEE. Compared before what the switch
    # reported, so a quick second change doesn't resend what Zigbee2MQTT hasn't echoed yet.
    written: dict[str, dict[str, Value]] = field(default_factory=dict)
    # Every indicator value ever sent, by IEEE; saved to INDICATOR_FILE. The bottom layer of
    # what a switch has: Zigbee2MQTT doesn't retain device state, so after a restart a switch
    # reports nothing until it next talks, and without this every parameter would be rewritten.
    sent: dict[str, dict[str, Value]] = field(default_factory=dict)
    indicator_file: str = INDICATOR_FILE
    # The notifications on each switch (by IEEE) as far as the app knows; saved to STATE_FILE.
    notifications: dict[str, Notifications] = field(default_factory=dict)
    state_file: str = STATE_FILE
    # When the running sequence started (time.monotonic()), or None with no sequence showing.
    _sequence_start: float | None = field(default=None, init=False, repr=False)
    _step_periods: frozenset[float] = field(default=frozenset(), init=False, repr=False)
    # Reconciles at each step of a showing sequence.
    _ticker: asyncio.Task | None = field(default=None, init=False, repr=False)
    # Keys a sequence step wrote by group and nothing has read back since, by IEEE: what those
    # switches report for them is stale, so `sent` is trusted instead.
    _unread: dict[str, set[str]] = field(default_factory=dict, init=False, repr=False)
    # `sent` changed by more than sequence steps since it was last saved.
    _sent_dirty: bool = field(default=False, init=False, repr=False)

    async def initialize(self) -> None:
        global _instance
        self._loop = asyncio.get_running_loop()
        self._reconcile_task: asyncio.Task | None = None
        self._zigbee = zigbee.ZigBeeClient(self.logger, self.addon_config)
        await self._zigbee.initialize()
        self._mqtt = mqtt.MqttClient(self.logger, self.addon_config)

        switches = self._switches()
        rooms = sorted({room_of(d) for d in switches})
        self.logger.info(f"Found {len(switches)} switches with LED bars in {len(rooms)} rooms")
        self._load_notifications()
        self._load_sent()

        await self._restore_setting()
        self._publish_discovery()
        self._publish_state()
        self._mqtt.publish(f"{TOPIC}/rooms", {"rooms": rooms}, retain=True)
        self._mqtt.subscribe(f"{TOPIC}/set", self._on_command)
        # Retained requests come back here too, so they survive a restart.
        self._mqtt.subscribe(f"{TOPIC}/request/+", self._on_request)
        for base in self.addon_config["zigbee_base_topics"]:
            self._mqtt.subscribe(f"{base}/bridge/event", self._on_bridge_event)

        _instance = self
        self._groups_task: asyncio.Task | None = None
        self._groups_dirty = False
        self._zigbee.add_groups_listener(
            lambda base: self._loop.call_soon_threadsafe(self._schedule_group_maintenance))
        self._schedule_group_maintenance()
        self._schedule_reconcile(delay=DEBOUNCE_S)
        self._resync_task = asyncio.create_task(self._resync_forever())

    async def _restore_setting(self) -> None:
        """The light's retained state is the last house setting; read it before taking commands."""
        restored = asyncio.Event()

        def on_state(topic: str, payload: str) -> None:
            try:
                self.setting = Setting().merge(json.loads(payload))
            except (ValueError, TypeError) as e:
                self.logger.warning(f"Ignoring unreadable saved LED setting {payload!r}: {e}")
            self._loop.call_soon_threadsafe(restored.set)

        self._mqtt.subscribe(f"{TOPIC}/state", on_state)
        try:
            await asyncio.wait_for(restored.wait(), 3)
        except asyncio.TimeoutError:
            self.logger.info("No saved LED setting; starting off")
        self._mqtt.unsubscribe(f"{TOPIC}/state", on_state)

    def _load_notifications(self) -> None:
        try:
            with open(self.state_file) as f:
                saved = json.load(f)
            self.notifications = {k: Notifications.from_json(v) for k, v in saved.items()}
        except FileNotFoundError:
            self.logger.info("No saved notification state; clearing notifications once")
        except (ValueError, TypeError, AttributeError) as e:
            self.logger.warning(f"Unreadable {self.state_file} ({e}); clearing notifications once")

    def _load_sent(self) -> None:
        try:
            with open(self.indicator_file) as f:
                saved = json.load(f)
            self.sent = {
                ieee: {k: v if isinstance(v, str) else int(v) for k, v in params.items()}
                for ieee, params in saved.items()
            }
        except FileNotFoundError:
            pass
        except (ValueError, TypeError, AttributeError) as e:
            self.logger.warning(f"Unreadable {self.indicator_file} ({e}); ignoring it")

    def _save_sent(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.indicator_file), exist_ok=True)
            with open(self.indicator_file + ".tmp", "w") as f:
                json.dump(self.sent, f)
            os.replace(self.indicator_file + ".tmp", self.indicator_file)
        except OSError as e:
            self.logger.warning(f"Couldn't save {self.indicator_file}: {e}")

    def _save_notifications(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
            with open(self.state_file + ".tmp", "w") as f:
                json.dump({k: v.to_json() for k, v in self.notifications.items()}, f)
            os.replace(self.state_file + ".tmp", self.state_file)
        except OSError as e:
            self.logger.warning(f"Couldn't save {self.state_file}: {e}")

    # Public API for other apps in this add-on.

    def request(self, request_id: str, data: dict) -> None:
        """Ask for a look on some rooms/switches; see Request.parse for `data`. Replaces any
        earlier request with the same id. Call from the event loop."""
        self.requests[request_id] = Request.parse(request_id, data, time.monotonic())
        self._on_requests_changed()

    def release(self, request_id: str) -> None:
        """Drop a request; its switches go back to the next request or the house setting."""
        if self.requests.pop(request_id, None) is not None:
            self._on_requests_changed()

    # Resolution.

    def _switches(self) -> list[zigbee.ZigBeeDevice]:
        devices = [
            d for d in self._zigbee._devices_by_ieee.values()
            if d.manufacturer == "Inovelli" and d.model_id in LED_MODELS
        ]
        return sorted(devices, key=lambda d: d.friendly_name)

    def _desired(self, device: zigbee.ZigBeeDevice, now: float) -> SwitchLook:
        """The highest-priority whole-bar request (else the house setting), with each LED's
        highest-priority single-LED request over it unless the bar's request outranks it."""
        live = [
            r for r in self.requests.values()
            if (r.expires_at is None or r.expires_at > now) and r.targets(device)
        ]
        bars = [r for r in live if r.led is None]
        top = max(bars, key=lambda r: r.priority) if bars else None
        leds: dict[int, Look] = {}
        for r in sorted((r for r in live if r.led is not None), key=lambda r: -r.priority):
            if top is None or r.priority >= top.priority:
                leds.setdefault(r.led, r.look)
        return SwitchLook(top.look if top else self.setting.look(), tuple(sorted(leds.items())))

    def _drop_expired(self, now: float) -> None:
        for rid in [rid for rid, r in self.requests.items() if r.expires_at and r.expires_at <= now]:
            self.logger.info(f"LED request {rid!r} expired")
            del self.requests[rid]

    def _current(self, device: zigbee.ZigBeeDevice, stale: frozenset[str] = frozenset()) -> dict:
        """What the switch has: what it reported (except `stale` keys), over what was ever sent,
        under what was just sent (and not echoed yet)."""
        ieee = device.ieee_address
        reported = {k: v for k, v in device.state.properties.items() if k not in stale}
        return self.sent.get(ieee, {}) | reported | self.written.get(ieee, {})

    # Reconcile.

    def _schedule_reconcile(self, delay: float) -> None:
        # Restart from the top on every change; finished switches have nothing left to send.
        if self._reconcile_task and not self._reconcile_task.done():
            self._reconcile_task.cancel()
        self._reconcile_task = asyncio.create_task(self._reconcile(delay))

    async def _reconcile(self, delay: float) -> None:
        await asyncio.sleep(delay)
        now = time.monotonic()
        self._drop_expired(now)
        self._arm_next_expiry(now)
        switches = self._switches()
        changed: set[str] = set()
        counts = {"group": 0, "unicast": 0, "other": 0}
        try:
            queues = self._plan(switches, now)
            # A network the watchdog reports as struggling gets nothing; the next reconcile or
            # the resync sends what it missed.
            held = [base for base in queues if zigbee_watchdog.degraded(base)]
            if held:
                self.logger.info(f"Holding LED writes to {', '.join(held)} while the network recovers")
                queues = {base: q for base, q in queues.items() if base not in held}
            await asyncio.gather(*(self._drain(q, changed, counts) for q in queues.values()))
        finally:
            # A sequence step changes every bar every few seconds; keep that out of the log and
            # off the disk. A restart then may send one step again.
            if self._sent_dirty or self._sequence_start is None:
                self._save_sent()
                self._sent_dirty = False
            if changed:
                self._save_notifications()
                quiet = self._sequence_start is not None and not counts["other"]
                self.logger.log(
                    logging.DEBUG if quiet else logging.INFO,
                    f"Updated LED bars on {len(changed)} of {len(switches)} switches "
                    f"({counts['group']} group, {counts['unicast']} unicast messages)"
                )

    def _plan(self, switches: list[zigbee.ZigBeeDevice], now: float) -> dict[str, list[Message]]:
        """Every message this reconcile sends, by network, in order: indicator writes (groups,
        their read-backs, then each switch) before any notification, so an animation always
        starts on top of an indicator in its own color."""
        plans: dict[str, Plan] = {}
        looks = [self._desired(device, now) for device in switches]
        elapsed = self._sequence_clock([lk.bar for lk in looks], now)
        for device, look in zip(switches, looks):
            ieee = device.ieee_address
            target = switch_indicator(look, elapsed)
            stepping = bool(look.bar.steps)
            stale = frozenset(self._unread.get(ieee, ())) | (STEP_KEYS if stepping else frozenset())
            # Remember what the switch reported too, so after a restart its values are known
            # before it talks again.
            reported = device.state.properties
            known = self.sent.setdefault(ieee, {})
            for k in target.keys() - stale:
                if isinstance(reported.get(k), (int, str)) and known.get(k) != reported[k]:
                    known[k] = reported[k]
                    self._sent_dirty = True
            current = self._current(device, stale)
            want, had = switch_notifications(look), self.notifications.get(ieee, "unknown")
            plans[ieee] = Plan(device, target, {k: v for k, v in target.items() if current.get(k) != v},
                               stepping, want, had, want.bar != _bar(had))

        groups = {key: [plans[ieee] for ieee in sorted(members)]
                  for key, members in self._usable_groups(switches).items()}
        writes: dict[str, list[Message]] = {d.base_topic: [] for d in switches}
        reads: dict[str, list[Message]] = {d.base_topic: [] for d in switches}
        effects: dict[str, list[Message]] = {d.base_topic: [] for d in switches}

        for (base, name), members in groups.items():
            # Every member must want the same value, so one room request keeps its keys off its
            # network's leds_all.
            # shortcut: all-members rule, add exclusion-by-unicast-after if room requests become common
            payload = {
                k: v for k, v in members[0].target.items()
                if all(m.target[k] == v for m in members)
                and sum(k in m.needs for m in members) >= GROUP_MIN
            }
            if not payload:
                continue
            touched = frozenset(m.device.ieee_address for m in members if payload.keys() & m.needs.keys())
            for m in members:
                for k in payload:
                    m.needs.pop(k, None)
            stepping = all(m.stepping for m in members)
            for chunk in chunks(payload):
                # Members don't report a group write; a group read makes each one report. Not
                # for a sequence's steps: that would be a broadcast and a reply from every member
                # every few seconds. What was sent stands in for their reports until it ends.
                read = [k for k in chunk if not (stepping and k in STEP_KEYS)]
                writes[base].append(Message(
                    f"{base}/{name}/set", chunk, True,
                    self._wrote(members, chunk, unread=chunk.keys() - set(read), step=not read),
                    touched, step=not read))
                if read:
                    reads[base].append(Message(f"{base}/{name}/get", {k: "" for k in read}, True,
                                               self._read(members, read)))
                    for m in members:
                        m.reading |= set(read)
        for p in plans.values():
            step = p.stepping and p.needs.keys() <= STEP_KEYS
            p.reading |= p.needs.keys()  # a switch reports what it's sent itself
            for chunk in chunks(p.needs):
                writes[p.device.base_topic].append(Message(
                    f"{p.device.base_topic}/{p.device.friendly_name}/set", chunk, False,
                    self._wrote([p], chunk, step=step), frozenset([p.device.ieee_address]), step))
        self._read_back_unread(plans, groups, reads)

        # Groups carry only bar notifications; single LEDs are per switch anyway.
        for (base, name), members in groups.items():
            want = members[0].want.bar
            pending = [m for m in members if m.notify]
            if len(pending) < GROUP_MIN or any(m.want.bar != want for m in members):
                continue
            had = "unknown" if any(m.had == "unknown" for m in pending) else _bar(pending[0].had)
            effects[base] += self._notify(f"{base}/{name}/set", True, members, want, had)
        for p in plans.values():
            topic = f"{p.device.base_topic}/{p.device.friendly_name}/set"
            if p.notify:
                effects[p.device.base_topic] += self._notify(topic, False, [p], p.want.bar, _bar(p.had))
            effects[p.device.base_topic] += self._notify_leds(topic, p)

        return {base: writes[base] + reads[base] + effects[base] for base in writes}

    def _notify(self, topic: str, group: bool, members: list[Plan], want: Notification,
                had: Notification | str) -> list[Message]:
        """Messages that put bar notification `want` on `members` (which had `had`)."""
        touched = frozenset(m.device.ieee_address for m in members if m.notify)
        payloads = notification_payloads(want, had)
        cleared = any(p.get("led_effect", {}).get("effect") == "clear_effect" for p in payloads)
        for m in members:
            m.notify = False
            m.bar_cleared |= cleared

        def applied() -> None:
            for m in members:
                ieee = m.device.ieee_address
                leds = () if had == "unknown" else self.notifications.get(ieee, Notifications()).leds
                if cleared:
                    # A bar clear may clear single LEDs too: forget the ones still wanted, so
                    # they're sent again even if this reconcile is cut short.
                    wanted = dict(m.want.leds)
                    leds = tuple((n, e) for n, e in leds if n not in wanted)
                self.notifications[ieee] = Notifications(want, leds)

        messages = [Message(topic, payload, group) for payload in payloads]
        if messages:
            messages[-1].applied, messages[-1].touched = applied, touched
        return messages

    def _notify_leds(self, topic: str, p: Plan) -> list[Message]:
        """Messages that put `p`'s single-LED notifications on its switch, after its bar's."""
        want = dict(p.want.leds)
        had = {} if p.had == "unknown" else dict(p.had.leds)
        if p.bar_cleared:
            had = {n: e for n, e in had.items() if n not in want}
        ieee = p.device.ieee_address
        messages = []
        for n in range(1, LEDS_PER_BAR + 1):
            if want.get(n) == had.get(n):
                continue

            def applied(n: int = n) -> None:
                state = self.notifications.get(ieee, Notifications())
                leds = dict(state.leds)
                if n in want:
                    leds[n] = want[n]
                else:
                    leds.pop(n, None)
                self.notifications[ieee] = replace(state, leds=tuple(sorted(leds.items())))

            messages.append(Message(topic, led_payload(n, want.get(n)), False, applied,
                                    frozenset([ieee])))
        return messages

    def _wrote(self, members: list[Plan], params: dict[str, Value], unread: frozenset[str] = frozenset(),
               step: bool = False) -> Callable[[], None]:
        """Bookkeeping for a write of `params` to `members`; `unread` are the keys it doesn't
        read back."""
        def applied() -> None:
            for m in members:
                ieee = m.device.ieee_address
                self.written.setdefault(ieee, {}).update(params)
                self.sent.setdefault(ieee, {}).update(params)
                stale = (self._unread.pop(ieee, set()) - params.keys()) | unread
                if stale:
                    self._unread[ieee] = stale
            if not step:
                self._sent_dirty = True
        return applied

    def _read(self, members: list[Plan], keys) -> Callable[[], None]:
        def applied() -> None:
            for m in members:
                ieee = m.device.ieee_address
                stale = self._unread.pop(ieee, set()) - set(keys)
                if stale:
                    self._unread[ieee] = stale
        return applied

    def _read_back_unread(self, plans: dict[str, Plan], groups: dict[tuple[str, str], list[Plan]],
                          reads: dict[str, list[Message]]) -> None:
        """Once a sequence stops showing, read back what its steps wrote, so the switches'
        reports count again: by group where every member needs the same read, else each switch."""
        pending = {ieee: frozenset(keys - plans[ieee].reading) for ieee, keys in self._unread.items()
                   if ieee in plans and not plans[ieee].stepping and keys - plans[ieee].reading}
        for (base, name), members in groups.items():
            keys = pending.get(members[0].device.ieee_address)
            if keys and len(members) >= GROUP_MIN and all(
                    pending.get(m.device.ieee_address) == keys for m in members):
                reads[base].append(Message(f"{base}/{name}/get", {k: "" for k in sorted(keys)},
                                           True, self._read(members, keys)))
                for m in members:
                    del pending[m.device.ieee_address]
        for ieee, keys in pending.items():
            d = plans[ieee].device
            reads[d.base_topic].append(Message(f"{d.base_topic}/{d.friendly_name}/get",
                                               {k: "" for k in sorted(keys)}, False,
                                               self._read([plans[ieee]], keys)))

    async def _drain(self, queue: list[Message], changed: set[str], counts: dict[str, int]) -> None:
        """Send one network's messages in order, paced."""
        last_group = None
        for n, message in enumerate(queue):
            if n:
                wait = PACE_S
                if message.group and last_group is not None:
                    wait = max(wait, last_group + GROUP_PACE_S - self._loop.time())
                await asyncio.sleep(wait)
            try:
                self._mqtt.publish(message.topic, message.payload)
            except Exception as e:  # one failed publish shouldn't stop the rest
                self.logger.warning(f"LED command {message.topic} failed: {e}")
                continue
            if message.group:
                last_group = self._loop.time()
            message.applied()
            changed |= message.touched
            counts["group" if message.group else "unicast"] += 1
            counts["other"] += not message.step

    # Sequences.

    def _sequence_clock(self, looks: list[Look], now: float) -> float:
        """Seconds into the running sequence; starts the ticker when a sequence starts showing
        and stops it when none is left."""
        self._step_periods = frozenset(lk.step_s for lk in looks if lk.steps)
        if not self._step_periods:
            self._sequence_start = None
            if self._ticker:
                self._ticker.cancel()
                self._ticker = None
            return 0.0
        if self._sequence_start is None:
            self._sequence_start = now
        if self._ticker is None or self._ticker.done():
            self._ticker = asyncio.create_task(self._tick_forever())
        return now - self._sequence_start

    async def _tick_forever(self) -> None:
        """Reconcile at every step boundary of whichever sequences are showing. The step comes
        from the clock, so a late or cancelled reconcile can't drift the switches apart."""
        while self._sequence_start is not None and self._step_periods:
            elapsed = time.monotonic() - self._sequence_start
            # Just past the boundary, so the reconcile lands in the new step.
            await asyncio.sleep(min((int(elapsed / p) + 1) * p - elapsed for p in self._step_periods)
                                + SEQUENCE_MARGIN_S)
            self._schedule_reconcile(0)

    # Groups.

    def _group_members(self) -> dict[tuple[str, str], frozenset[str]]:
        """Current members of the app's groups as Zigbee2MQTT reports them."""
        return {
            (g.base_topic, g.friendly_name): frozenset(g.members)
            for g in self._zigbee._groups_by_id.values() if g.friendly_name in GROUPS
        }

    def _usable_groups(self, switches: list[zigbee.ZigBeeDevice]
                       ) -> dict[tuple[str, str], frozenset[str]]:
        """Groups whose members are exactly what they should be, in GROUPS order per network.
        Anything else (missing, mid-change) means unicast for those switches."""
        current = self._group_members()
        return {key: want for key, want in desired_groups(switches).items()
                if want and current.get(key) == want}

    def _schedule_group_maintenance(self) -> None:
        if self._groups_task and not self._groups_task.done():
            self._groups_dirty = True
            return
        self._groups_task = asyncio.create_task(self._maintain_groups_until_settled())

    async def _maintain_groups_until_settled(self) -> None:
        # Each change republishes the group list; go again once for whatever arrived meanwhile.
        # Capped so a change Zigbee2MQTT never reflects can't loop forever.
        for _ in range(3):
            self._groups_dirty = False
            try:
                await self._maintain_groups()
            except Exception as e:
                self.logger.warning(f"LED group maintenance failed: {e}")
            if not self._groups_dirty:
                return

    async def _maintain_groups(self) -> None:
        """Create the app's groups and fix their membership. Membership changes cost a message
        to each switch, so only what's wrong is sent."""
        current = self._group_members()
        names = {d.ieee_address: d.friendly_name for d in self._zigbee._devices_by_ieee.values()}
        for (base, name), want in desired_groups(self._switches()).items():
            have = current.get((base, name))
            if have is None and not want:
                continue
            if have == want:
                continue
            self.logger.info(f"LED group {base}/{name}: {len(want - (have or frozenset()))} to add, "
                             f"{len((have or frozenset()) - want)} to remove")
            if have is None:
                await self._zigbee.create_group(base, name)
            if want and not have:
                # Zigbee2MQTT makes a Home Assistant light for every group when it gets its
                # first member; this option only takes effect if it's set before that.
                await self._zigbee.set_group_options(base, name, GROUP_OPTIONS)
            for ieee in sorted(want - (have or frozenset())):
                await self._zigbee.add_group_member(base, name, names[ieee])
            for ieee in sorted((have or frozenset()) - want):
                device = names.get(ieee, ieee)
                await self._zigbee.remove_group_member(base, name, device)

    def _arm_next_expiry(self, now: float) -> None:
        expiries = [r.expires_at for r in self.requests.values() if r.expires_at]
        if expiries:
            self._loop.call_later(max(0.0, min(expiries) - now) + 0.1, self._schedule_reconcile, 0)

    async def _resync_forever(self) -> None:
        """Compare against what the switches report, so anything that drifted (a change in the
        Zigbee2MQTT UI, a missed write, a group membership change) is put back."""
        while True:
            await asyncio.sleep(RESYNC_S)
            self.written.clear()
            self._schedule_group_maintenance()
            self._schedule_reconcile(delay=0)

    # House setting (the Home Assistant light).

    def _publish_discovery(self) -> None:
        self._mqtt.publish(DISCOVERY_TOPIC, {
            "name": "Switch LED Bars",
            "unique_id": "scripts_led_bars",
            "default_entity_id": "light.switch_led_bars",
            "icon": "mdi:led-strip-variant",
            "schema": "json",
            "command_topic": f"{TOPIC}/set",
            "state_topic": f"{TOPIC}/state",
            "brightness": True,
            "brightness_scale": 100,
            "supported_color_modes": ["hs"],
            "effect": True,
            "effect_list": EFFECTS,
            "device": {
                "identifiers": ["scripts_leds"],
                "name": "Scripts LED Bars",
                "manufacturer": "krconv/home-addons",
                "model": "Scripts add-on",
            },
        }, retain=True)

    def _publish_state(self) -> None:
        self._mqtt.publish(f"{TOPIC}/state", self.setting.state_payload(), retain=True)

    def _on_command(self, topic: str, payload: str) -> None:
        """Runs on the MQTT client thread."""
        try:
            command = json.loads(payload)
            if not isinstance(command, dict):
                raise ValueError("not an object")
        except ValueError as e:
            self.logger.warning(f"Ignoring invalid LED command {payload!r}: {e}")
            return
        self._loop.call_soon_threadsafe(self._set, command)

    def _set(self, command: dict) -> None:
        new = self.setting.merge(command)
        changed = new != self.setting
        self.setting = new
        self._publish_state()
        if changed:
            self.logger.info(f"LED house setting: {new.state_payload()}")
            self._schedule_reconcile(delay=DEBOUNCE_S)

    # Requests over MQTT.

    def _on_request(self, topic: str, payload: str) -> None:
        """Runs on the MQTT client thread. An empty payload releases the request."""
        request_id = topic.rsplit("/", 1)[-1]
        if not payload.strip():
            self._loop.call_soon_threadsafe(self.release, request_id)
            return
        try:
            data = json.loads(payload)
            if not isinstance(data, dict):
                raise ValueError("not an object")
            Request.parse(request_id, data, 0)  # validate on this thread, apply on the loop
        except (ValueError, TypeError, KeyError) as e:
            self.logger.warning(f"Ignoring invalid LED request {request_id!r} {payload!r}: {e}")
            return
        self._loop.call_soon_threadsafe(self.request, request_id, data)

    def _on_requests_changed(self) -> None:
        self._mqtt.publish(
            f"{TOPIC}/requests",
            {rid: r.summary() for rid, r in sorted(self.requests.items())},
            retain=True,
        )
        self._schedule_reconcile(delay=DEBOUNCE_S)

    # Rejoins.

    def _on_bridge_event(self, topic: str, payload: str) -> None:
        """A switch that rejoins (power cut, re-pair) keeps its indicator parameters but loses
        its notification; send that again."""
        try:
            event = json.loads(payload)
        except ValueError:
            return
        if event.get("type") not in ("device_announce", "device_joined"):
            return
        ieee = str((event.get("data") or {}).get("ieee_address", ""))
        self._loop.call_soon_threadsafe(self._on_rejoin, ieee)

    def _on_rejoin(self, ieee: str) -> None:
        if self.notifications.get(ieee, Notifications()) == Notifications():
            return
        self.notifications[ieee] = Notifications()
        self._loop.call_later(REJOIN_SETTLE_S, self._schedule_reconcile, 0)
