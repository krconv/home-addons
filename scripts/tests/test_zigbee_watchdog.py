import asyncio
import json
import logging

import pytest

from src import zigbee, zigbee_watchdog
from src.zigbee_watchdog import (DEVICE_FAILURE_WINDOW_S, SWITCH_SAMPLE_MAX_AGE_S, SwitchSample,
                                 ERRORS_TO_SUSPECT, MAX_HEALS_PER_HOUR, OFFLINE_HEAL_S, SETTLE_S,
                                 Health, ZigbeeWatchdogApp, default_networks, failed_device,
                                 is_coordinator_timeout)

SRSP = ("Publish 'set' 'ledColorWhenOn' to 'leds_all' failed: 'Error: Write 19 manuSpecificInovelli(...) "
        "failed (SRSP - AF - dataRequestExt after 6000ms)'")
NO_ROUTE = ("Publish 'set' 'brightness' to 'Light' failed: 'Error: ZCL command ... failed "
            "(Data request failed with error: 'NWK_NO_ROUTE' (0xcd))'")


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeMqtt:
    connection_id = object()

    def __init__(self):
        self.subs, self.published = {}, []

    async def initialize(self):
        pass

    def subscribe(self, topic, callback):
        self.subs[topic] = callback

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload))


class FakeZigbee:
    def __init__(self, devices, answers):
        self._devices_by_ieee = {d.ieee_address: d for d in devices}
        self.answers = answers
        self.probed = []

    async def initialize(self):
        pass

    async def is_device_responsive(self, device, timeout=120):
        self.probed.append(device.friendly_name)
        return self.answers


def switch(name, base="zigbee2mqtt-a"):
    return zigbee.ZigBeeDevice(
        base_topic=base, type="Router", ieee_address="0x" + name.encode().hex()[:16],
        network_address=1, friendly_name=name, interview_completed=True, interviewing=False,
        supported=True, manufacturer="Inovelli", model_id="VZM31-SN",
        state=zigbee.ZigBeeDeviceState(properties={}))


@pytest.fixture
def app(monkeypatch):
    clock, calls, fake_mqtt = Clock(), [], FakeMqtt()
    fake_zigbee = FakeZigbee([switch("Stairway Switch A"), switch("Hall Switch", "zigbee2mqtt-b")], False)
    monkeypatch.setattr(zigbee_watchdog.mqtt, "MqttClient", lambda *a: fake_mqtt)
    monkeypatch.setattr(zigbee_watchdog.zigbee, "ZigBeeClient", lambda *a: fake_zigbee)

    real_sleep = asyncio.sleep

    async def no_sleep(seconds):
        clock.t += seconds
        await real_sleep(0)

    monkeypatch.setattr(zigbee_watchdog.asyncio, "sleep", no_sleep)

    async def post(path, body):
        calls.append((path, body))
        if path == "/services/hassio/addon_restart":
            fake_mqtt.subs[f"{body['addon'].split('_', 1)[1]}/bridge/state"]("t", '{"state":"online"}')

    a = ZigbeeWatchdogApp(logging.getLogger("test"),
                          {"zigbee_base_topics": ["zigbee2mqtt-a", "zigbee2mqtt-b"]}, {},
                          post=post, clock=clock, watch=False)
    a._mqtt, a._zigbee = fake_mqtt, fake_zigbee
    a.calls, a.clock, a.fake_mqtt, a.fake_zigbee = calls, clock, fake_mqtt, fake_zigbee
    yield a
    zigbee_watchdog._instance = None


def log(app, base, message, level="error"):
    app.fake_mqtt.subs[f"{base}/bridge/logging"]("t", json.dumps({"level": level, "message": message}))


def run(coro):
    """Run one step; the app's background watch loop never gets past its first sleep here."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_default_networks_follow_the_base_topic():
    [a] = default_networks(["zigbee2mqtt-a"])
    assert a.reset_switch == "switch.zigbee_coordinator_a_zigbee_restart"
    assert a.addon == "2d7b3298_zigbee2mqtt-a"
    assert a.label == "A"


def test_only_coordinator_timeouts_count():
    assert is_coordinator_timeout(SRSP)
    assert is_coordinator_timeout("failed (AREQ - AF - dataConfirm after 3000ms)")
    assert not is_coordinator_timeout(NO_ROUTE)


def test_heals_a_wedged_coordinator(app):
    run(app.initialize())
    for _ in range(ERRORS_TO_SUSPECT):
        log(app, "zigbee2mqtt-a", SRSP)
    log(app, "zigbee2mqtt-a", NO_ROUTE)
    assert zigbee_watchdog.degraded("zigbee2mqtt-a")
    assert not zigbee_watchdog.degraded("zigbee2mqtt-b")

    run(app.check(app.networks[0]))

    services = [p for p, _ in app.calls]
    assert services[:2] == ["/services/switch/turn_on", "/services/hassio/addon_restart"]
    assert app.calls[0][1] == {"entity_id": "switch.zigbee_coordinator_a_zigbee_restart"}
    assert app.calls[1][1] == {"addon": "2d7b3298_zigbee2mqtt-a"}
    assert services[2] == "/services/notify/mobile_app_kodeys_iphone"
    assert app.fake_zigbee.probed == ["Stairway Switch A"]
    # Settling: errors right after the restart don't count, and LED writes stay held.
    log(app, "zigbee2mqtt-a", SRSP)
    assert len(app.health["zigbee2mqtt-a"].errors) == 0
    assert zigbee_watchdog.degraded("zigbee2mqtt-a")
    app.clock.t += SETTLE_S
    assert not zigbee_watchdog.degraded("zigbee2mqtt-a")


def test_busy_but_answering_network_is_left_alone(app):
    run(app.initialize())
    app.fake_zigbee.answers = True
    for _ in range(ERRORS_TO_SUSPECT):
        log(app, "zigbee2mqtt-a", SRSP)
    run(app.check(app.networks[0]))
    assert app.calls == []
    assert not zigbee_watchdog.degraded("zigbee2mqtt-a")


def test_few_errors_do_nothing(app):
    run(app.initialize())
    for _ in range(ERRORS_TO_SUSPECT - 1):
        log(app, "zigbee2mqtt-a", SRSP)
    run(app.check(app.networks[0]))
    assert app.calls == [] and app.fake_zigbee.probed == []


def test_old_errors_age_out(app):
    run(app.initialize())
    for _ in range(ERRORS_TO_SUSPECT):
        log(app, "zigbee2mqtt-a", SRSP)
        app.clock.t += 40
    run(app.check(app.networks[0]))
    assert app.calls == []


def test_offline_bridge_is_restarted(app):
    run(app.initialize())
    app.fake_mqtt.subs["zigbee2mqtt-b/bridge/state"]("t", '{"state":"offline"}')
    run(app.check(app.networks[1]))
    assert app.calls == []
    app.clock.t += OFFLINE_HEAL_S
    run(app.check(app.networks[1]))
    assert app.calls[1] == ("/services/hassio/addon_restart", {"addon": "2d7b3298_zigbee2mqtt-b"})


def test_gives_up_after_the_hourly_cap(app):
    run(app.initialize())
    h = app.health["zigbee2mqtt-a"]
    for _ in range(MAX_HEALS_PER_HOUR):
        h.healed(app.clock(), "earlier")
    app.clock.t += SETTLE_S
    for _ in range(ERRORS_TO_SUSPECT):
        log(app, "zigbee2mqtt-a", SRSP)
    run(app.check(app.networks[0]))
    run(app.check(app.networks[0]))
    services = [p for p, _ in app.calls]
    assert "/services/hassio/addon_restart" not in services
    assert services == ["/services/notify/mobile_app_kodeys_iphone"]  # once, not every check
    state = [p for t, p in app.fake_mqtt.published if t == "scripts/zigbee_watchdog/zigbee2mqtt-a"][-1]
    assert state["problem"] and state["status"] == "gave up"
    # The hour passes: it may heal again.
    app.clock.t += 3600
    for _ in range(ERRORS_TO_SUSPECT):
        log(app, "zigbee2mqtt-a", SRSP)
    run(app.check(app.networks[0]))
    assert "/services/hassio/addon_restart" in [p for p, _ in app.calls]


def test_health_ignores_errors_while_healing():
    h = Health()
    h.healing = True
    h.error(0)
    assert not h.errors


def overflow(name):
    return (f"Publish 'get' 'state' to '{name}' failed: 'Error: Read 1 genOnOff([\"onOff\"]) failed "
            "(Data request failed with error: 'MAC_TRANSACTION_OVERFLOW' (0xf1))'")


def test_failed_device_names_the_target():
    assert failed_device(overflow("Nook Switch")) == "Nook Switch"
    assert failed_device("Failed to read state of 'Hallway Switch C' after reconnect "
                         "(ZCL command 0x1/1 genOnOff.read failed (Timeout after 10000ms))") == "Hallway Switch C"
    assert failed_device(NO_ROUTE) == "Light"
    assert failed_device("Entity 'West Bathroom Ceiling Light B' is unknown") is None


def test_one_unplugged_switch_and_its_six_bulbs_do_not_degrade_bridge(app):
    run(app.initialize())
    base = "zigbee2mqtt-a"
    targets = ["Main Bedroom Switch", *(f"Main Bedroom Ceiling Light {s}" for s in "ABCDEF")]
    for target in targets:
        log(app, base, overflow(target))

    run(app.check(app.networks[0]))

    state = [p for t, p in app.fake_mqtt.published if t == f"scripts/zigbee_watchdog/{base}"][-1]
    assert (zigbee_watchdog.degraded(base), state["problem"], app.calls) == (False, False, [])
    assert state["devices_failing_10m"] == 7

    app.clock.t += DEVICE_FAILURE_WINDOW_S + 1
    assert app.health[base].failing_devices(app.clock()) == 0


@pytest.mark.parametrize("total,failed,hold", [(1, 1, False), (2, 1, False), (4, 2, True),
                                               (5, 2, False), (5, 3, True)])
def test_only_fresh_independent_timeouts_hold_traffic(app, total, failed, hold):
    run(app.initialize())
    base = "zigbee2mqtt-a"
    connection = app.fake_mqtt.connection_id
    assert zigbee_watchdog.probe_session(base, connection) is None
    app.fake_mqtt.subs[f"{base}/bridge/state"]("t", "online")
    session = zigbee_watchdog.probe_session(base, connection)
    sample = SwitchSample(app.clock(), total, failed, total - failed)
    zigbee_watchdog.observe(base, session, sample)
    assert zigbee_watchdog.degraded(base) is hold
    assert not zigbee_watchdog.degraded("zigbee2mqtt-b")
    run(app.check(app.networks[0]))
    assert app.calls == []
    state = app.fake_mqtt.published[-1][1]
    assert state["problem"] is hold
    assert state["circuits_unknown"] == total - failed
    assert zigbee_watchdog.probe_session(base, connection) is session
    app.clock.t += SWITCH_SAMPLE_MAX_AGE_S
    assert not zigbee_watchdog.degraded(base)


def test_switch_evidence_does_not_cross_a_bridge_or_broker_restart(app):
    run(app.initialize())
    base = "zigbee2mqtt-a"
    state = app.fake_mqtt.subs[f"{base}/bridge/state"]
    state("t", "online")
    session = zigbee_watchdog.probe_session(base, app.fake_mqtt.connection_id)
    sample = SwitchSample(app.clock(), 2, 2, 0)
    zigbee_watchdog.observe(base, session, sample)
    assert zigbee_watchdog.degraded(base)
    state("t", "offline")
    assert zigbee_watchdog.degraded(base)
    state("t", "online")
    zigbee_watchdog.observe(base, session, sample)
    assert not zigbee_watchdog.degraded(base)
    session = zigbee_watchdog.probe_session(base, app.fake_mqtt.connection_id)
    assert session is not None
    app.fake_mqtt.connection_id = object()
    zigbee_watchdog.observe(base, session, sample)
    assert not zigbee_watchdog.degraded(base)
