import asyncio
import json
import logging

import pytest

from src import leds_app, zigbee
from src.leds_app import (EFFECTS, OFF, LedsApp, Look, Notifications, Request, Setting, chunks,
                          desired_groups, indicator, inovelli_color, look_for, notification,
                          notification_payloads, room_of, SwitchLook, switch_indicator, SEQUENCES)

FACTORY = indicator(Look(kind="bar"))
DARK = indicator(OFF)
STEP = SEQUENCES["christmas"][0]


def device(name, base="zigbee2mqtt-a", ieee=None, model="VZM31-SN", manufacturer="Inovelli",
           props=None):
    return zigbee.ZigBeeDevice(
        base_topic=base, type="Router", ieee_address=ieee or "0x" + name.encode().hex()[:16],
        network_address=1, friendly_name=name, interview_completed=True, interviewing=False,
        supported=True, manufacturer=manufacturer, model_id=model,
        state=zigbee.ZigBeeDeviceState(properties=dict(DARK if props is None else props)),
    )


class FakeZigbee:
    """Devices and groups as the bridges report them; bridge requests are recorded and applied."""

    def __init__(self, devices):
        self._devices_by_ieee = {zigbee.normalize_ieee(d.ieee_address): d for d in devices}
        self._groups_by_id = {}
        self.requests = []

    def add_group(self, base, name, members=()):
        self._groups_by_id[f"{base[-1]}-{len(self._groups_by_id) + 1}"] = zigbee.ZigBeeGroup(
            base_topic=base, id=len(self._groups_by_id) + 1, friendly_name=name,
            members=sorted(members))

    def device(self, ieee):
        return self._devices_by_ieee[zigbee.normalize_ieee(ieee)]

    def group(self, base, name):
        return next((g for g in self._groups_by_id.values()
                     if g.base_topic == base and g.friendly_name == name), None)

    def _ieee(self, device):
        return next((d.ieee_address for d in self._devices_by_ieee.values()
                     if d.friendly_name == device), device)

    async def create_group(self, base, name):
        self.requests.append((base, "group/add", name, None))
        self.add_group(base, name)

    async def set_group_options(self, base, name, options):
        self.requests.append((base, "group/options", name, options))

    async def add_group_member(self, base, group, device):
        self.requests.append((base, "group/members/add", group, device))
        self.group(base, group).members.append(self._ieee(device))

    async def remove_group_member(self, base, group, device):
        self.requests.append((base, "group/members/remove", group, device))
        self.group(base, group).members.remove(self._ieee(device))


class FakeMqtt:
    """Records publishes and models Zigbee2MQTT: a set on a switch is echoed into its reported
    state; a set on a group changes the members but isn't reported until a get on the group."""

    def __init__(self, devices, zb):
        self.published = []
        self.by_name = {d.friendly_name: d for d in devices}
        self.actual = {d.friendly_name: dict(d.state.properties) for d in devices}
        self.zb = zb

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload))
        parts = topic.split("/")
        if len(parts) != 3:
            return
        base, name, verb = parts
        values = {k: v for k, v in payload.items() if isinstance(v, (int, str))}
        if name in self.by_name and verb == "set":
            self.actual[name].update(values)
            self.by_name[name].state.properties.update(values)
        elif (group := self.zb.group(base, name)) is not None:
            for ieee in group.members:
                member = self.zb.device(ieee).friendly_name
                if verb == "set":
                    self.actual[member].update(values)
                else:
                    self.by_name[member].state.properties.update(
                        {k: self.actual[member][k] for k in payload if k in self.actual[member]})

    def sets(self):
        return [(t.split("/")[1], p) for t, p in self.published if t.endswith("/set")]

    def messages(self, base):
        return [(t.split("/", 1)[1], p) for t, p in self.published if t.startswith(base + "/")]

    def clear(self):
        self.published.clear()


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(leds_app, "PACE_S", 0)
    monkeypatch.setattr(leds_app, "GROUP_PACE_S", 0)
    monkeypatch.setattr(leds_app, "DEBOUNCE_S", 0)


@pytest.fixture
def make_app(tmp_path):
    def make(devices, known=True, groups=None):
        a = LedsApp(logger=logging.getLogger("test"), addon_config={}, app_config={},
                    state_file=str(tmp_path / "leds" / "notifications.json"),
                    indicator_file=str(tmp_path / "leds" / "indicator.json"))
        a._zigbee = FakeZigbee(devices)
        if groups == "desired":
            groups = {k: v for k, v in desired_groups(a._switches()).items() if v}
        for (base, name), members in (groups or {}).items():
            a._zigbee.add_group(base, name, members)
        a._mqtt = FakeMqtt(devices, a._zigbee)
        a._reconcile_task = None
        a._groups_task = None
        if known:
            a.notifications = {d.ieee_address: Notifications() for d in devices}
        return a
    return make


def house():
    return [device("Kitchen Switch A", ieee="0x1"), device("Kitchen Switch B", ieee="0x2"),
            device("Nook Switch", base="zigbee2mqtt-b", ieee="0x3")]


def network(per_network):
    """Switches S00.. on zigbee2mqtt-a, then as many on zigbee2mqtt-b."""
    return [device(f"S{i:02}", base="zigbee2mqtt-a" if i < per_network else "zigbee2mqtt-b",
                   ieee=f"0x{i:02}") for i in range(2 * per_network)]


async def settle(a):
    for _ in range(3):
        await asyncio.sleep(0)
        for task in (a._reconcile_task, a._groups_task):
            if task:
                await task


def run(a, *steps):
    async def go():
        a._loop = asyncio.get_running_loop()
        for step in steps:
            step()
            await settle(a)
    asyncio.run(go())


def keys(sets):
    return {k for _, p in sets for k in p}


# Pure functions.

def test_colors_map_to_inovelli_scale():
    assert inovelli_color(0, 100) == 0
    assert inovelli_color(120, 100) == 85
    assert inovelli_color(200, 5) == 255  # unsaturated reads as white


def test_rooms_come_from_switch_names():
    assert room_of(device("Kitchen Switch A")) == "kitchen"
    assert room_of(device("Main Bedroom Switch")) == "main bedroom"
    assert room_of(device("Driveway")) == "driveway"


def test_off_turns_the_bars_dark():
    assert (DARK["ledIntensityWhenOn"], DARK["ledIntensityWhenOff"]) == (0, 0)
    assert DARK["defaultLed3ColorWhenOn"] == 255 and DARK["defaultLed3IntensityWhenOn"] == 101
    assert notification(OFF) is None


def test_solid_is_indicator_only_and_follows_brightness():
    look = Setting(on=True, effect="solid", hue=120, brightness=40).look()
    p = indicator(look)
    assert (p["ledColorWhenOn"], p["ledColorWhenOff"]) == (85, 85)
    assert (p["ledIntensityWhenOn"], p["ledIntensityWhenOff"]) == (40, 1)
    assert p["onOffLedMode"] == "All"
    assert p["defaultLed1IntensityWhenOff"] == 101
    assert all(p[f"defaultLed{n}IntensityWhenOff"] == 0 for n in range(2, 8))
    assert all(p[f"defaultLed{n}IntensityWhenOn"] == 101 for n in range(1, 8))
    assert notification(look) is None


def test_animation_sets_the_indicator_to_the_same_color():
    look = look_for("pulse", 170, 60)
    assert indicator(look)["ledColorWhenOn"] == 170
    assert notification(look) == ("pulse", 170, 60)


def test_notification_payloads():
    assert notification_payloads(None, None) == []
    assert notification_payloads(None, ("pulse", 0, 100))[0]["led_effect"]["effect"] == "clear_effect"
    assert len(notification_payloads(None, "unknown")) == 8  # bar and every single LED
    assert notification_payloads(("chase", 0, 50), None)[0]["led_effect"]["duration"] == 255


def test_merge_ignores_unknown_effects_and_clamps_brightness():
    s = Setting().merge({"state": "ON", "effect": "disco", "brightness": 400})
    assert s.on and s.effect == "solid" and s.brightness == 100


def test_state_payload_round_trips():
    s = Setting(on=True, effect="christmas", hue=30, saturation=80, brightness=55)
    assert Setting().merge(json.loads(json.dumps(s.state_payload()))) == s


def test_request_parse():
    r = Request.parse("x", {"rooms": ["Kitchen"], "effect": "pulse", "color": {"h": 120, "s": 100}}, 0)
    assert r.look == Look("bar", "pulse", 85, 100) and r.rooms == {"kitchen"}
    for bad in ({"effect": "disco"}, {"color": 0, "color_b": 85}, {"colour": 0}):
        with pytest.raises(ValueError):
            Request.parse("x", bad, 0)


def test_groups_split_by_global_index():
    groups = desired_groups(network(2))
    assert groups[("zigbee2mqtt-a", "leds_all")] == {"0x00", "0x01"}
    assert groups[("zigbee2mqtt-b", "leds_even")] == {"0x02"}
    assert groups[("zigbee2mqtt-b", "leds_odd")] == {"0x03"}


def test_chunks_cap_keys_per_write():
    assert [len(c) for c in chunks(FACTORY)] == [8, 8, 8, 8, 1]
    assert chunks({}) == []


# The app.

def test_only_inovelli_led_switches_are_targeted(make_app):
    a = make_app([device("Kitchen Switch A"), device("Bulb", manufacturer="Signify", model="LCA001"),
                  device("Fan", model="VZM35-SN")])
    assert [d.friendly_name for d in a._switches()] == ["Fan", "Kitchen Switch A"]


def test_startup_matching_the_switches_sends_nothing(make_app):
    a = make_app(house())
    run(a, lambda: a._schedule_reconcile(0))
    assert a._mqtt.sets() == []


def test_first_run_clears_notifications_once(make_app):
    a = make_app(house(), known=False)
    run(a, lambda: a._schedule_reconcile(0))
    assert len(a._mqtt.sets()) == 3 * 8
    a._mqtt.clear()
    run(a, lambda: a._schedule_reconcile(0))
    assert a._mqtt.sets() == []
    saved = json.load(open(a.state_file))
    assert saved == {ieee: {"bar": None, "leds": {}} for ieee in ("0x1", "0x2", "0x3")}


def test_without_groups_each_switch_gets_one_message_of_changed_parameters(make_app):
    a = make_app(house())
    run(a, lambda: a._set({"state": "ON", "effect": "solid", "color": {"h": 0, "s": 100},
                           "brightness": 33}))
    assert sorted(a._mqtt.sets()) == [
        (name, {"ledColorWhenOn": 0, "ledColorWhenOff": 0, "ledIntensityWhenOn": 33,
                "ledIntensityWhenOff": 1})
        for name in ("Kitchen Switch A", "Kitchen Switch B", "Nook Switch")]


def test_brightness_change_is_one_write_per_switch(make_app):
    a = make_app(house())
    run(a, lambda: a._set({"state": "ON", "color": {"h": 0, "s": 100}}))
    a._mqtt.clear()
    run(a, lambda: a._set({"brightness": 10}))
    assert all(p == {"ledIntensityWhenOn": 10} for _, p in a._mqtt.sets())


def test_animation_sets_indicator_then_notification_and_off_darkens_both(make_app):
    a = make_app(house())
    run(a, lambda: a._set({"state": "ON", "effect": "chase", "color": {"h": 120, "s": 100}}))
    nook = [p for n, p in a._mqtt.sets() if n == "Nook Switch"]
    assert nook[0] == {"ledColorWhenOn": 85, "ledColorWhenOff": 85, "ledIntensityWhenOn": 100,
                       "ledIntensityWhenOff": 1}
    assert nook[1]["led_effect"]["effect"] == "chase" and len(nook) == 2
    a._mqtt.clear()
    run(a, lambda: a._set({"state": "OFF"}))
    nook = [p for n, p in a._mqtt.sets() if n == "Nook Switch"]
    assert nook[0] == {"ledColorWhenOn": 170, "ledColorWhenOff": 170, "ledIntensityWhenOn": 0,
                       "ledIntensityWhenOff": 0}
    assert nook[1]["led_effect"]["effect"] == "clear_effect" and len(nook) == 2


def test_room_request_overrides_house_and_release_restores_it(make_app):
    a = make_app(house())
    run(a, lambda: a._set({"state": "ON", "color": {"h": 240, "s": 100}}))
    a._mqtt.clear()
    run(a, lambda: a.request("health", {"rooms": ["kitchen"], "effect": "fast_blink", "color": 0}))
    assert {n for n, _ in a._mqtt.sets()} == {"Kitchen Switch A", "Kitchen Switch B"}
    a._mqtt.clear()
    run(a, lambda: a.release("health"))
    sets = a._mqtt.sets()
    assert {n for n, _ in sets} == {"Kitchen Switch A", "Kitchen Switch B"}
    assert {"ledColorWhenOn", "led_effect"} <= keys(sets)


def test_higher_priority_request_wins(make_app):
    a = make_app(house())
    run(a, lambda: a.request("low", {"color": 85, "priority": 10}),
        lambda: a.request("high", {"switches": ["Nook Switch"], "effect": "pulse", "priority": 90}))
    assert a.notifications["0x3"].bar[0] == "pulse"
    assert a.written["0x1"]["ledColorWhenOn"] == 85


def test_expired_request_is_dropped(make_app, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(leds_app.time, "monotonic", lambda: clock[0])
    a = make_app(house())
    run(a, lambda: a.request("blip", {"rooms": ["nook"], "effect": "pulse", "expires_s": 5}))
    assert a.notifications["0x3"].bar[0] == "pulse"
    clock[0] = 106.0
    run(a, lambda: a._schedule_reconcile(0))
    assert "blip" not in a.requests and a.notifications["0x3"].bar is None


def test_mqtt_request_and_empty_payload_release(make_app):
    a = make_app(house())

    async def go():
        a._loop = asyncio.get_running_loop()
        a._on_request("scripts/leds/request/test", json.dumps({"rooms": ["Nook"], "effect": "chase"}))
        await asyncio.sleep(0)
        await settle(a)
        assert a.notifications["0x3"].bar[0] == "chase"
        a._on_request("scripts/leds/request/test", "")
        await asyncio.sleep(0)
        await settle(a)
        assert a.notifications["0x3"].bar is None
        a._on_request("scripts/leds/request/bad", "{\"effect\": \"disco\"}")
        await asyncio.sleep(0)
        assert "bad" not in a.requests

    asyncio.run(go())


def test_drift_is_put_back_on_resync(make_app):
    a = make_app(house())
    run(a, lambda: a._set({"state": "ON", "color": {"h": 0, "s": 100}}))
    a._mqtt.clear()
    # Someone changes a switch in the Zigbee2MQTT UI; the switch reports it.
    a._zigbee.device("0x2").state.properties["ledColorWhenOn"] = 42
    a.written.clear()
    run(a, lambda: a._schedule_reconcile(0))
    assert a._mqtt.sets() == [("Kitchen Switch B", {"ledColorWhenOn": 0})]


def test_new_change_cancels_a_half_sent_rollout(make_app, monkeypatch):
    monkeypatch.setattr(leds_app, "PACE_S", 0.002)
    a = make_app([device(f"S{i:02}", ieee=f"0x{i}") for i in range(20)])

    async def go():
        a._loop = asyncio.get_running_loop()
        a._set({"state": "ON", "effect": "christmas"})
        await asyncio.sleep(0.05)
        a._set({"effect": "pulse", "color": {"h": 0, "s": 100}})
        await settle(a)

    asyncio.run(go())
    assert all(n.bar == ("pulse", 0, 100) for n in a.notifications.values())
    assert all(a._current(d)["defaultLed2ColorWhenOn"] == 255 for d in a._switches())


def test_rejoined_switch_gets_its_notification_again(make_app, monkeypatch):
    monkeypatch.setattr(leds_app, "REJOIN_SETTLE_S", 0)
    a = make_app(house())
    run(a, lambda: a._set({"state": "ON", "effect": "aurora"}))
    a._mqtt.clear()

    async def go():
        a._loop = asyncio.get_running_loop()
        a._on_rejoin("0x3")
        await asyncio.sleep(0.01)
        await settle(a)

    asyncio.run(go())
    assert a._mqtt.sets() == [("Nook Switch", {"led_effect": {
        "effect": "aurora", "color": 0, "level": 100, "duration": 255}})]


def test_effect_list():
    assert EFFECTS[0] == "solid" and "christmas" in EFFECTS
    assert not [e for e in EFFECTS if e.startswith("christmas_")]
    assert len(EFFECTS) == len(set(EFFECTS))


def test_restart_with_nothing_reported_sends_nothing(make_app):
    a = make_app(house())
    run(a, lambda: a._set({"state": "ON", "color": {"h": 120, "s": 100}}))
    assert json.load(open(a.indicator_file))["0x1"]["ledColorWhenOn"] == 85

    # Restart: Zigbee2MQTT doesn't retain device state, so the switches report nothing yet.
    b = make_app([device(d.friendly_name, base=d.base_topic, ieee=d.ieee_address, props={})
                  for d in house()], known=False)
    b.state_file, b.indicator_file = a.state_file, a.indicator_file
    b._load_notifications()
    b._load_sent()
    b.setting = a.setting
    run(b, lambda: b._schedule_reconcile(0))
    assert b._mqtt.sets() == []


def test_without_saved_values_unreported_parameters_are_written(make_app):
    a = make_app([device("Nook Switch", ieee="0x3", props={})])
    run(a, lambda: a._schedule_reconcile(0))
    sets = a._mqtt.sets()
    assert [len(p) for _, p in sets] == [8, 8, 8, 8, 1]
    assert {k: v for _, p in sets for k, v in p.items()} == DARK


def test_a_report_overrides_the_saved_value(make_app):
    a = make_app(house())
    a.sent = {"0x1": {"ledColorWhenOn": 170}}
    a._zigbee.device("0x1").state.properties["ledColorWhenOn"] = 42
    run(a, lambda: a._schedule_reconcile(0))
    assert a._mqtt.sets() == [("Kitchen Switch A", {"ledColorWhenOn": 170})]


def test_unreadable_indicator_file_is_ignored(make_app):
    a = make_app(house())
    import os
    os.makedirs(os.path.dirname(a.indicator_file), exist_ok=True)
    open(a.indicator_file, "w").write("{not json")
    a._load_sent()
    assert a.sent == {}


# Groups.

def test_house_color_change_goes_to_groups_then_reads_back(make_app):
    a = make_app(network(3), groups="desired")
    run(a, lambda: a._set({"state": "ON", "color": {"h": 0, "s": 100}}))
    red = {"ledColorWhenOn": 0, "ledColorWhenOff": 0, "ledIntensityWhenOn": 100,
           "ledIntensityWhenOff": 1}
    for base in ("zigbee2mqtt-a", "zigbee2mqtt-b"):
        assert a._mqtt.messages(base) == [
            ("leds_all/set", red),
            ("leds_all/get", {k: "" for k in red}),
        ]
    assert all(d.state.properties["ledColorWhenOn"] != 85 for d in a._switches())
    a._mqtt.clear()
    a.written.clear()
    run(a, lambda: a._schedule_reconcile(0))
    assert a._mqtt.published == []


def test_a_group_with_the_wrong_members_is_not_used(make_app):
    a = make_app(network(3), groups="desired")
    a._zigbee.group("zigbee2mqtt-a", "leds_all").members.remove("0x02")
    run(a, lambda: a._set({"state": "ON", "color": {"h": 0, "s": 100}}))
    assert sorted(n for n, _ in a._mqtt.messages("zigbee2mqtt-a")) == ["S00/set", "S01/set", "S02/set"]
    assert [n for n, _ in a._mqtt.messages("zigbee2mqtt-b")] == ["leds_all/set", "leds_all/get"]


def test_a_room_request_keeps_its_keys_off_that_networks_group(make_app):
    a = make_app(network(3), groups="desired")
    run(a, lambda: (a.request("health", {"switches": ["S00"], "color": 85}),
                    a._set({"state": "ON", "color": {"h": 0, "s": 100}})))
    a_msgs = a._mqtt.messages("zigbee2mqtt-a")
    assert a_msgs[0] == ("leds_all/set", {"ledIntensityWhenOn": 100, "ledIntensityWhenOff": 1})
    assert ("S00/set", {"ledColorWhenOn": 85, "ledColorWhenOff": 85}) in a_msgs
    assert ("S01/set", {"ledColorWhenOn": 0, "ledColorWhenOff": 0}) in a_msgs
    assert [n for n, _ in a._mqtt.messages("zigbee2mqtt-b")] == ["leds_all/set", "leds_all/get"]
    assert [a._current(d)["ledColorWhenOn"] for d in a._switches()] == [85] + [0] * 5


def test_animation_indicator_writes_precede_every_animation(make_app):
    a = make_app(network(6), groups="desired")
    run(a, lambda: (a.request("one", {"switches": ["S07"], "effect": "pulse", "color": 42}),
                    a._set({"state": "ON", "effect": "chase"})))
    for base in ("zigbee2mqtt-a", "zigbee2mqtt-b"):
        msgs = a._mqtt.messages(base)
        effects = [i for i, (_, p) in enumerate(msgs) if "led_effect" in p]
        writes = [i for i, (_, p) in enumerate(msgs) if "led_effect" not in p]
        assert effects and max(writes) < min(effects)
    assert ("leds_all/set", {"led_effect": {"effect": "chase", "color": 0, "level": 100,
                                            "duration": 255}}) in a._mqtt.messages("zigbee2mqtt-a")
    # S07's own animation keeps the others off zigbee2mqtt-b's leds_all; its parity group takes them.
    assert ("leds_even/set", {"led_effect": {"effect": "chase", "color": 0, "level": 100,
                                             "duration": 255}}) in a._mqtt.messages("zigbee2mqtt-b")
    assert ("S07/set", {"led_effect": {"effect": "pulse", "color": 42, "level": 100,
                                       "duration": 255}}) in a._mqtt.messages("zigbee2mqtt-b")


def test_a_key_fewer_than_group_min_switches_need_goes_unicast(make_app):
    a = make_app(network(3), groups="desired")
    for ieee in ("0x00", "0x01"):
        a._zigbee.device(ieee).state.properties["ledColorWhenOn"] = 42
    run(a, lambda: a._schedule_reconcile(0))
    assert sorted(a._mqtt.sets()) == [("S00", {"ledColorWhenOn": 170}),
                                      ("S01", {"ledColorWhenOn": 170})]


def test_missing_groups_are_created_disabled_before_their_first_member(make_app):
    a = make_app(network(3))
    run(a, a._schedule_group_maintenance)
    reqs = [r for r in a._zigbee.requests if r[0] == "zigbee2mqtt-a" and r[2] == "leds_odd"]
    assert reqs == [
        ("zigbee2mqtt-a", "group/add", "leds_odd", None),
        ("zigbee2mqtt-a", "group/options", "leds_odd",
         {"homeassistant": {"light": {"enabled_by_default": False}}}),
        ("zigbee2mqtt-a", "group/members/add", "leds_odd", "S01"),
    ]
    desired = {k: v for k, v in desired_groups(a._switches()).items() if v}
    assert a._usable_groups(a._switches()) == desired
    a._zigbee.requests.clear()
    run(a, a._schedule_group_maintenance)
    assert a._zigbee.requests == []


def test_wrong_members_are_fixed_and_other_groups_left_alone(make_app):
    a = make_app(network(3), groups="desired")
    gone = "0x0000000000000099"
    a._zigbee.group("zigbee2mqtt-a", "leds_all").members.append(gone)
    a._zigbee.group("zigbee2mqtt-b", "leds_odd").members.remove("0x05")
    a._zigbee.add_group("zigbee2mqtt-a", "a-1", ["0x00", gone])
    run(a, a._schedule_group_maintenance)
    assert a._zigbee.requests == [
        ("zigbee2mqtt-a", "group/members/remove", "leds_all", "0x0000000000000099"),
        ("zigbee2mqtt-b", "group/members/add", "leds_odd", "S05"),
    ]
    assert a._zigbee.group("zigbee2mqtt-a", "a-1").members == sorted(["0x00", gone])
    assert a._usable_groups(a._switches()) == desired_groups(a._switches())


def test_bridge_groups_are_parsed_and_replaced():
    cls = next(c.cell_contents for c in zigbee.ZigBeeClient.__closure__
               if isinstance(c.cell_contents, type))
    c = cls.__new__(cls)
    c.logger = logging.getLogger("test")
    c._groups_by_id = {"b-1": zigbee.ZigBeeGroup(base_topic="zigbee2mqtt-b", id=1, friendly_name="x")}
    c._groups_listeners = []
    seen = []
    c.add_groups_listener(seen.append)
    on_groups = c._on_groups_received("zigbee2mqtt-a", asyncio.Event())
    on_groups("zigbee2mqtt-a/bridge/groups", json.dumps([{"id": 1, "friendly_name": "old", "members": []}]))
    on_groups("zigbee2mqtt-a/bridge/groups", json.dumps([{
        "id": 7, "friendly_name": "leds_all", "scenes": [],
        "members": [{"ieee_address": "0x00124B0012345678", "endpoint": 1},
                    {"ieee_address": "0x00124B0012345678", "endpoint": 2}]}]))
    assert sorted(c._groups_by_id) == ["a-7", "b-1"]
    assert c._groups_by_id["a-7"].members == ["0x00124b0012345678"]
    assert seen == ["zigbee2mqtt-a", "zigbee2mqtt-a"]


# Single LEDs.

DINING = "Dining Room Switch A"
BOB = {"switches": [DINING], "led": 7, "effect": "solid", "color": 42, "level": 100,
       "priority": 60}


def with_dining():
    return house() + [device(DINING, ieee="0x4")]


def led_keys(n, color, level):
    return {f"defaultLed{n}ColorWhenOn": color, f"defaultLed{n}ColorWhenOff": color,
            f"defaultLed{n}IntensityWhenOn": level, f"defaultLed{n}IntensityWhenOff": level}


def dark_with(n, color, level):
    """A dark bar showing only LED n: the bar stays at 1 and the other LEDs are off."""
    others = {f"defaultLed{m}IntensityWhen{s}": 0 for m in range(1, 8) if m != n
              for s in ("On", "Off")}
    return (DARK | {"ledIntensityWhenOn": 1, "ledIntensityWhenOff": 1, "onOffLedMode": "All"}
            | others | led_keys(n, color, level))


def merged(sets):
    out = {}
    for _, p in sets:
        out |= p
    return out


def test_led_request_parse():
    r = Request.parse("bob", BOB, 0)
    assert r.led == 7 and r.look == Look("bar", "solid", 42, 100)
    assert Request.parse("bob", BOB | {"effect": "pulse"}, 0).look.effect == "pulse"
    assert Request.parse("x", {}, 0).led is None
    for bad in ({"led": 0}, {"led": 8}, {"led": "7"}, {"led": True}, {"led": 7, "effect": "off"},
                {"led": 7, "effect": "christmas"}, {"led": 7, "effect": "siren"},
                {"led": 7, "effect": "slow_siren"}, {"led": 7, "color_b": 85}):
        with pytest.raises(ValueError):
            Request.parse("x", bad, 0)


def test_led_request_summary_includes_led():
    assert Request.parse("bob", BOB, 0).summary()["led"] == 7
    assert Request.parse("x", {}, 0).summary()["led"] is None


def test_solid_led_writes_only_that_led_on_that_switch(make_app):
    a = make_app(with_dining())
    run(a, lambda: a.request("bob", BOB))
    sets = a._mqtt.sets()
    assert {n for n, _ in sets} == {DINING} and [len(p) for _, p in sets] == [8, 5]
    assert DARK | merged(sets) == dark_with(7, 42, 100)
    assert a.notifications["0x4"] == Notifications()


def test_led_hides_under_a_higher_priority_bar_request_and_returns(make_app):
    a = make_app(with_dining())
    run(a, lambda: a.request("bob", BOB),
        lambda: a.request("alarm", {"switches": [DINING], "color": 0, "priority": 90}))
    dining = a._zigbee.device("0x4")
    assert a._current(dining) == indicator(look_for("solid", 0, 100))
    run(a, lambda: a.request("alarm", {"switches": [DINING], "color": 0, "priority": 60}))
    assert a._current(dining)["defaultLed7ColorWhenOn"] == 42  # ties go to the LED
    a._mqtt.clear()
    run(a, lambda: a.release("alarm"))
    assert a._current(dining) == dark_with(7, 42, 100)


def test_releasing_a_led_restores_its_sync_values(make_app):
    a = make_app(with_dining())
    run(a, lambda: a.request("bob", BOB))
    a._mqtt.clear()
    run(a, lambda: a.release("bob"))
    assert {n for n, _ in a._mqtt.sets()} == {DINING}
    assert a._current(a._zigbee.device("0x4")) == DARK


def test_animated_led_sends_indicator_then_led_effect_and_release_clears_it(make_app):
    a = make_app(with_dining())
    run(a, lambda: a.request("bob", BOB))
    a._mqtt.clear()
    run(a, lambda: a.request("bob", BOB | {"effect": "pulse", "color": 0}))
    assert a._mqtt.sets() == [
        (DINING, {"defaultLed7ColorWhenOn": 0, "defaultLed7ColorWhenOff": 0}),
        (DINING, {"individual_led_effect": {"led": "7", "effect": "pulse", "color": 0,
                                            "level": 100, "duration": 255}}),
    ]
    assert a.notifications["0x4"] == Notifications(None, ((7, ("pulse", 0, 100)),))
    a._mqtt.clear()
    run(a, lambda: a.release("bob"))
    sets = a._mqtt.sets()
    assert DARK | merged(sets[:-1]) == DARK
    assert sets[-1] == (DINING, {"individual_led_effect": {"led": "7", "effect": "clear_effect",
                                                           "color": 0, "level": 0, "duration": 0}})
    assert a.notifications["0x4"] == Notifications()


def test_a_bar_clear_sends_the_led_effects_again(make_app):
    a = make_app(network(3), groups="desired")
    pulse = {"switches": ["S01"], "led": 2, "effect": "pulse", "color": 0}
    run(a, lambda: a._set({"state": "ON", "effect": "chase"}), lambda: a.request("bob", pulse))
    assert a.notifications["0x01"] == Notifications(("chase", 0, 100), ((2, ("pulse", 0, 100)),))
    a._mqtt.clear()
    run(a, lambda: a._set({"state": "OFF"}))
    effects = [(n, p) for n, p in a._mqtt.messages("zigbee2mqtt-a") if "effect" in str(p)]
    assert effects == [
        ("leds_all/set", {"led_effect": {"effect": "clear_effect", "color": 0, "level": 0,
                                         "duration": 0}}),
        ("S01/set", {"individual_led_effect": {"led": "2", "effect": "pulse", "color": 0,
                                               "level": 100, "duration": 255}}),
    ]
    assert a.notifications["0x01"] == Notifications(None, ((2, ("pulse", 0, 100)),))


def test_old_notification_file_loads(make_app):
    a = make_app(house(), known=False)
    import os
    os.makedirs(os.path.dirname(a.state_file), exist_ok=True)
    json.dump({"0x1": ["pulse", 0, 100], "0x2": None}, open(a.state_file, "w"))
    a._load_notifications()
    assert a.notifications == {"0x1": Notifications(("pulse", 0, 100)), "0x2": Notifications()}


def test_restart_with_a_led_request_sends_nothing(make_app):
    a = make_app(with_dining())
    bob = BOB | {"effect": "pulse", "color": 0}
    run(a, lambda: a._set({"state": "ON", "effect": "aurora"}), lambda: a.request("bob", bob))
    b = make_app([device(d.friendly_name, base=d.base_topic, ieee=d.ieee_address, props={})
                  for d in with_dining()], known=False)
    b.state_file, b.indicator_file = a.state_file, a.indicator_file
    b._load_notifications()
    b._load_sent()
    b.setting = a.setting
    b.requests["bob"] = Request.parse("bob", bob, 0)
    run(b, lambda: b._schedule_reconcile(0))
    assert b._mqtt.sets() == []
    assert b.notifications == a.notifications


def test_a_lit_bar_keeps_its_own_intensities_under_a_led():
    look = SwitchLook(look_for("solid", 0, 60), ((7, look_for("solid", 42, 100)),))
    params = switch_indicator(look)
    assert (params["ledIntensityWhenOn"], params["ledIntensityWhenOff"]) == (60, 1)
    assert params["defaultLed1IntensityWhenOn"] == 101


# Sequences.

def colors(color):
    return {"ledColorWhenOn": color, "ledColorWhenOff": color}


RED_BAR = {"ledColorWhenOn": 0, "ledColorWhenOff": 0, "ledIntensityWhenOn": 100,
           "ledIntensityWhenOff": 1}
BASES = ("zigbee2mqtt-a", "zigbee2mqtt-b")


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(leds_app.time, "monotonic", lambda: now[0])
    return now


def step(a, clock, by=STEP):
    clock[0] += by
    a._mqtt.clear()
    run(a, lambda: a._schedule_reconcile(0))


def test_christmas_swaps_the_bar_between_red_and_green():
    look = look_for("christmas", 170, 40)
    assert [indicator(look, t)["ledColorWhenOn"] for t in (0, STEP - 0.1, STEP, 2 * STEP - 0.1, 2 * STEP)] == [
        0, 0, 85, 85, 0]
    assert all(indicator(look, t)["ledIntensityWhenOn"] == 40 for t in (0, STEP))
    assert notification(look) is None


def test_christmas_steps_are_one_group_color_write_per_network(make_app, clock, caplog):
    a = make_app(network(3), groups="desired")
    run(a, lambda: a._set({"state": "ON", "color": {"h": 0, "s": 100}}))
    a._mqtt.clear()
    run(a, lambda: a._set({"effect": "christmas"}))
    assert a._mqtt.sets() == [] and a._ticker is not None  # already red
    caplog.set_level(logging.DEBUG)
    for color in (85, 0, 85):
        caplog.clear()
        step(a, clock)
        for base in BASES:
            assert a._mqtt.messages(base) == [("leds_all/set", colors(color))]
        assert all(a._current(d, leds_app.STEP_KEYS)["ledColorWhenOn"] == color for d in a._switches())
        assert [r.levelno for r in caplog.records if "Updated LED bars" in r.message] == [logging.DEBUG]
    assert all(n == Notifications() for n in a.notifications.values())


def test_a_resync_mid_christmas_trusts_what_was_sent(make_app, clock):
    a = make_app(network(3), groups="desired")
    run(a, lambda: a._set({"state": "ON", "effect": "christmas"}))
    step(a, clock)
    # The switches never reported the green step; a resync must not take their stale red.
    assert all(d.state.properties["ledColorWhenOn"] != 85 for d in a._switches())
    a.written.clear()
    step(a, clock, 0.5)
    assert a._mqtt.published == []
    step(a, clock, STEP - 0.5)
    for base in BASES:
        assert a._mqtt.messages(base) == [("leds_all/set", colors(0))]


def test_christmas_from_dark_reads_back_only_the_intensities(make_app, clock):
    a = make_app(network(3), groups="desired")
    run(a, lambda: a._set({"state": "ON", "effect": "christmas"}))
    for base in BASES:
        assert a._mqtt.messages(base) == [
            ("leds_all/set", RED_BAR),
            ("leds_all/get", {"ledIntensityWhenOn": "", "ledIntensityWhenOff": ""})]


def test_switching_from_christmas_to_solid_stops_the_ticker_and_reads_back(make_app, clock):
    a = make_app(network(3), groups="desired")
    run(a, lambda: a._set({"state": "ON", "effect": "christmas"}))
    step(a, clock)
    a._mqtt.clear()
    run(a, lambda: a._set({"effect": "solid", "color": {"h": 120, "s": 100}}))
    # Already green from the last step: nothing to write, but the reports are fresh again.
    for base in BASES:
        assert a._mqtt.messages(base) == [
            ("leds_all/get", {"ledColorWhenOff": "", "ledColorWhenOn": ""})]
    assert a._ticker is None and a._sequence_start is None and a._unread == {}
    assert all(d.state.properties["ledColorWhenOn"] == 85 for d in a._switches())
    a._mqtt.clear()
    a.written.clear()
    run(a, lambda: a._schedule_reconcile(0))
    assert a._mqtt.published == []


def test_switching_to_another_color_writes_and_reads_back(make_app, clock):
    a = make_app(network(3), groups="desired")
    run(a, lambda: a._set({"state": "ON", "effect": "christmas"}))
    step(a, clock)
    a._mqtt.clear()
    run(a, lambda: a._set({"effect": "solid", "color": {"h": 240, "s": 100}}))
    for base in BASES:
        assert a._mqtt.messages(base) == [
            ("leds_all/set", colors(169)), ("leds_all/get", {k: "" for k in colors(169)})]
    assert a._unread == {}


def test_a_christmas_request_steps_its_switch_only(make_app, clock):
    a = make_app(house())
    run(a, lambda: a.request("xmas", {"switches": ["Nook Switch"], "effect": "christmas"}))
    assert a._mqtt.sets() == [("Nook Switch", RED_BAR)]
    for color in (85, 0):
        step(a, clock)
        assert a._mqtt.sets() == [("Nook Switch", colors(color))]
    a._mqtt.clear()
    run(a, lambda: a.release("xmas"))
    assert a._ticker is None
    assert a._mqtt.sets() == [("Nook Switch", {"ledColorWhenOn": 170, "ledColorWhenOff": 170,
                                               "ledIntensityWhenOn": 0, "ledIntensityWhenOff": 0})]


def test_restart_mid_christmas_rewrites_nothing_but_a_step(make_app, clock):
    a = make_app(network(3), groups="desired")
    run(a, lambda: a._set({"state": "ON", "effect": "christmas"}))
    step(a, clock)
    b = make_app([device(d.friendly_name, base=d.base_topic, ieee=d.ieee_address, props={})
                  for d in network(3)], known=False, groups="desired")
    b.state_file, b.indicator_file = a.state_file, a.indicator_file
    b._load_notifications()
    b._load_sent()
    b.setting = a.setting
    run(b, lambda: b._schedule_reconcile(0))
    # The saved file isn't rewritten for every step; at most a step goes out again.
    assert all(len(b._mqtt.messages(base)) <= 1 for base in BASES)
    assert keys(b._mqtt.sets()) <= {"ledColorWhenOn", "ledColorWhenOff"}
    step(b, clock)
    for base in BASES:
        assert b._mqtt.messages(base) == [("leds_all/set", colors(85))]


def test_the_ticker_advances_steps_on_its_own(make_app, monkeypatch):
    monkeypatch.setitem(leds_app.SEQUENCES, "christmas", (0.1, leds_app.SEQUENCES["christmas"][1]))
    a = make_app(network(3), groups="desired")

    async def go():
        a._loop = asyncio.get_running_loop()
        a._set({"state": "ON", "effect": "christmas"})
        await asyncio.sleep(0.27)
        a._set({"effect": "solid", "color": {"h": 240, "s": 100}})
        await settle(a)

    asyncio.run(go())
    sets = [p["ledColorWhenOn"] for n, p in a._mqtt.messages("zigbee2mqtt-a")
            if n.endswith("/set") and "ledColorWhenOn" in p]
    assert sets == [0, 85, 0, 169]
    assert a._ticker is None


# One LED with the load off.

def test_one_led_off_goes_to_every_switch_by_group_once(make_app):
    full_bar = {f"defaultLed{n}IntensityWhenOff": 101 for n in range(2, 8)}
    a = make_app([device(f"S{i:02}", base="zigbee2mqtt-a" if i < 3 else "zigbee2mqtt-b",
                         ieee=f"0x{i:02}", props=DARK | full_bar | {"onOffLedMode": "One"})
                  for i in range(6)],
                 groups="desired")
    run(a, lambda: a._schedule_reconcile(0))
    for base in BASES:
        sets = [p for t, p in a._mqtt.messages(base) if t == "leds_all/set"]
        assert {k: v for p in sets for k, v in p.items()} == {
            "onOffLedMode": "All", **{k: 0 for k in full_bar}}
        assert all(t.startswith("leds_all/") for t, _ in a._mqtt.messages(base))
    a._mqtt.clear()
    a.written.clear()
    a.sent.clear()
    run(a, lambda: a._schedule_reconcile(0))
    assert a._mqtt.published == []


def test_a_single_led_shows_with_the_load_off_over_the_bottom_led(make_app):
    a = make_app(with_dining())
    run(a, lambda: a._set({"state": "ON", "effect": "solid", "color": {"h": 0, "s": 100}}))
    a._mqtt.clear()
    run(a, lambda: a.request("bob", BOB))
    current = a._current(a._zigbee.device("0x4"))
    assert current["defaultLed7IntensityWhenOff"] == 100
    assert current["defaultLed1IntensityWhenOff"] == 101
    assert all(current[f"defaultLed{n}IntensityWhenOff"] == 0 for n in range(2, 7))


def test_saved_string_values_load(make_app):
    a = make_app(house())
    a.sent = {"0x1": {"onOffLedMode": "One", "ledColorWhenOn": 0}}
    a._save_sent()
    a.sent = {}
    a._load_sent()
    assert a.sent == {"0x1": {"onOffLedMode": "One", "ledColorWhenOn": 0}}
