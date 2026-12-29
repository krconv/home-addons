import asyncio
import datetime
import json
import logging
from types import SimpleNamespace

import pytest

from src import lights_app, zigbee, zigbee_watchdog
from src.lights_app import LightCircuit, LightCircuitHealth, LightDevice, SwitchDevice

BULB, GONE, SWITCH = "aa:00", "bb:00", "cc:00"
NOON = datetime.datetime(2026, 11, 20, 12, 0)
NIGHT = datetime.datetime(2026, 11, 20, 23, 0)
# ZigBeeClient is wrapped by utils.singleton; the class itself lives in the wrapper's closure.
ZigBeeClientClass = next(c.cell_contents for c in zigbee.ZigBeeClient.__closure__ if isinstance(c.cell_contents, type))


def device(ieee):
    return zigbee.ZigBeeDevice(
        base_topic="zigbee2mqtt-a", type="Router", ieee_address="0x" + ieee.replace(":", ""),
        network_address=1, friendly_name=ieee, interview_completed=True, interviewing=False,
        supported=True, state=zigbee.ZigBeeDeviceState(),
    )


def client(*ieees):
    c = ZigBeeClientClass.__new__(ZigBeeClientClass)
    c.logger = logging.getLogger("test")
    c._devices_by_ieee = {i: device(i) for i in ieees}
    c._devices_ieees_by_friendly_name = {i: i for i in ieees}
    c._inventory = {"zigbee2mqtt-a": set(ieees)}
    return c


def app(circuit_id="kitchen"):
    a = lights_app.LightsApp(logging.getLogger("test"), {}, {})
    a._zigbee = client(BULB, SWITCH)
    a._mqtt = SimpleNamespace(connection_id=object(), subscribe=lambda *args, **kwargs: None)
    a.resets = []

    async def reset(circuit, unresponsive, missing=()):
        a.resets.append(list(missing))
        return True

    async def health(circuit):
        missing_lights = a._zigbee.missing_ieees([d.ieee for d in circuit.lights])
        return LightCircuitHealth(unresponsive_devices=[], ungrouped_devices=[],
                                  missing_lights=missing_lights, is_healthy=not missing_lights)

    a._reset_and_reconnect_circuit = reset
    a._get_circuit_health = health
    circuit = LightCircuit(id=circuit_id, group_id="a1",
                           lights=[LightDevice(ieee=BULB), LightDevice(ieee=GONE)],
                           switches=[SwitchDevice(ieee=SWITCH, type="hardwired")])
    return a, circuit


def test_missing_devices_are_skipped_not_raised():
    c = client(BULB)
    assert [d.friendly_name for d in c.get_devices_by_ieee([BULB, GONE])] == [BULB]
    assert c.missing_ieees([BULB, GONE]) == [GONE]


def test_wait_for_devices_sees_a_rejoin():
    c = client()

    async def run():
        async def rejoin():
            await asyncio.sleep(0.01)
            c._devices_by_ieee[GONE] = device(GONE)
        asyncio.get_running_loop().create_task(rejoin())
        return await c.wait_for_devices([GONE], timeout=10)

    assert asyncio.run(run()) == []


def test_a_missing_light_triggers_a_rejoin_reset():
    a, circuit = app()
    assert asyncio.run(a._heal_circuit_if_needed(circuit, NOON)) is True
    assert a.resets == [[GONE]]


def test_a_missing_bedroom_light_waits_for_quiet_hours_to_end():
    a, circuit = app("main_bedroom")
    assert asyncio.run(a._heal_circuit_if_needed(circuit, NIGHT)) is False
    assert a.resets == []


def test_a_degraded_network_is_not_repaired(monkeypatch):
    a, circuit = app()
    monkeypatch.setattr(zigbee_watchdog, "degraded", lambda base: base == "zigbee2mqtt-a")
    assert asyncio.run(a._heal_circuit_if_needed(circuit, NOON)) is False
    assert a.resets == []


def test_health_checks_skip_a_degraded_network(monkeypatch):
    a, circuit = app()
    other = LightCircuit(id="porch", group_id="b1", lights=[LightDevice(ieee=GONE)],
                         switches=[SwitchDevice(ieee=SWITCH, type="hardwired")])
    a._config = lights_app.LightsConfig(circuits=[circuit, other], schedule=[])
    a._healing_circuits, a._sync_tasks = set(), {}
    checked = []

    async def heal(c, now):
        checked.append(c.id)
        return False

    a._heal_circuit_if_needed = heal
    a._calculate_circuit_lighting = lambda c, now: (100, 3000)
    monkeypatch.setattr(zigbee_watchdog, "degraded", lambda base: base == "zigbee2mqtt-a")
    asyncio.run(a._run_healthchecks("zigbee2mqtt-a", [circuit]))
    asyncio.run(a._run_healthchecks("zigbee2mqtt-b", [other]))
    assert checked == ["porch"]


def circuit(name, *switches, base="a"):
    return LightCircuit(id=name, group_id=f"{base}1",
                        switches=[SwitchDevice(ieee=i, type="hardwired") for i in switches])


def test_live_failure_hints_coalesce_per_bridge_and_recheck_only_affected_circuits(monkeypatch):
    a, _ = app()
    base = "zigbee2mqtt-a"
    circuits = [circuit("kitchen", "aa:00"), circuit("bedroom", "bb:00"), circuit("hall", "cc:00")]
    circuits[0].lights = [LightDevice(ieee="dd:00")]
    a._config = lights_app.LightsConfig(circuits=[*circuits, circuit("garage", "ee:00", base="b")], schedule=[])
    a._zigbee = client("aa:00", "bb:00", "cc:00", "dd:00", "ee:00")
    for d in a._zigbee._devices_by_ieee.values():
        d.model_id = "VZM31-SN"
    a._zigbee._devices_by_ieee["ee:00"].base_topic = "zigbee2mqtt-b"
    a._zigbee._inventory["zigbee2mqtt-b"] = {"ee:00"}
    a._healing_circuits, a._sync_tasks = set(), {}
    a._seconds_until_next_interval = lambda minutes: 900
    subscriptions, reads, checks, samples, delays = {}, [], [], [], []
    blocked = asyncio.Event()
    done = asyncio.Event()
    a._mqtt.subscribe = lambda topic, callback, **kwargs: subscriptions.update({topic: callback})
    failure = json.dumps({"level": "error", "message": "Publish 'set' 'state' to 'dd:00' failed: MAC_NO_ACK"})

    async def read(device, timeout):
        reads.append(device.friendly_name)
        return True

    async def heal(c, now):
        checks.append(c.id)
        if c.id == "garage":
            await blocked.wait()
        if checks.count("kitchen") == 2:
            done.set()
        return False

    async def scenario():
        a._loop = asyncio.get_running_loop()
        a._zigbee.is_device_responsive = read
        a._heal_circuit_if_needed = heal
        task = asyncio.create_task(a._health_loop())
        try:
            async with asyncio.timeout(1):
                while len(checks) < 4:
                    await asyncio.sleep(0)
                log = subscriptions[f"{base}/bridge/logging"]
                offline = subscriptions[f"{base}/+/availability"]
                log(f"{base}/bridge/logging", failure.replace("'set'", "'get'").replace("dd:00", "cc:00"))
                for _ in range(20):
                    log(f"{base}/bridge/logging", failure)
                    offline(f"{base}/bb:00/availability", '{"state":"offline"}')
                await done.wait()
                log(f"{base}/bridge/logging", failure)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    original_sleep = asyncio.sleep

    async def delay(seconds):
        if seconds == 60:
            delays.append(seconds)
            return
        await original_sleep(seconds)

    monkeypatch.setattr(zigbee_watchdog, "observe", lambda base, session, sample: samples.append((base, sample.total)))
    monkeypatch.setattr(asyncio, "sleep", delay)
    asyncio.run(scenario())
    assert delays == [60]
    assert checks[-2:] == ["bedroom", "kitchen"]
    assert checks.count("hall") == checks.count("garage") == 1
    assert reads.count("ee:00") == 1
    assert samples.count((base, 3)) == 2
    assert samples.count(("zigbee2mqtt-b", 1)) == 1


def test_removed_switch_cannot_vote_from_cached_inventory():
    c = client(SWITCH)
    base = "zigbee2mqtt-a"
    assert c.probe_target(base, SWITCH) is not None
    c._on_devices_received(base, asyncio.Event())("topic", "[]")
    assert c.probe_target(base, SWITCH) is None


def test_switch_sample_keeps_unknowns_and_collapses_shared_circuits(monkeypatch):
    a, _ = app()
    a._zigbee = client("aa:00", "bb:00", "cc:00", "dd:00", "ee:00")
    for d in a._zigbee._devices_by_ieee.values():
        d.model_id = "VZM31-SN"
    a._zigbee._devices_by_ieee["ee:00"].interviewing = True
    circuits = [circuit("first", "aa:00"), circuit("second", "bb:00"),
                circuit("linked", "0xAA00", "bb:00"), circuit("other", "cc:00"),
                circuit("not_ready", "ee:00"), circuit("absent", "ff:00"),
                circuit("no_sentinel"), circuit("broken_read", "dd:00")]
    calls, samples = [], []

    async def read(device, timeout):
        calls.append(device.friendly_name)
        if device.friendly_name == "dd:00":
            raise ConnectionError
        return False

    a._zigbee.is_device_responsive = read
    monkeypatch.setattr(zigbee_watchdog, "observe", lambda base, session, sample: samples.append(sample))
    asyncio.run(a._check_switches("zigbee2mqtt-a", circuits))
    assert calls == ["aa:00", "bb:00", "cc:00", "dd:00"] * 2
    sample, = samples
    assert (sample.total, sample.timed_out, sample.unknown) == (6, 2, 4)
    assert not sample.widespread(sample.started)


def test_fresh_switch_reads_clear_a_delivery_hold_without_waiting_for_expiry(monkeypatch):
    a, _ = app()
    base = "zigbee2mqtt-a"
    bridge = zigbee_watchdog.Health()
    clock = lights_app.time.monotonic
    bridge.bridge_state(True, clock(), a._mqtt.connection_id)
    watchdog = SimpleNamespace(health={base: bridge}, _mqtt=a._mqtt, _clock=clock)
    monkeypatch.setattr(zigbee_watchdog, "_instance", watchdog)
    a._zigbee = client("aa:00", "bb:00")
    for d in a._zigbee._devices_by_ieee.values():
        d.model_id = "VZM31-SN"
    circuits = [circuit("kitchen", "aa:00"), circuit("bedroom", "bb:00")]
    answers = iter([False, False, False, False, True, False, False])

    async def read(device, timeout):
        return next(answers)

    a._zigbee.is_device_responsive = read
    asyncio.run(a._check_switches(base, circuits))
    assert bridge.degraded(clock())
    asyncio.run(a._check_switches(base, circuits))
    assert not bridge.degraded(clock())
    assert bridge.sample.timed_out == 1


def test_startup_reads_bedrooms_first_and_confirms_before_repairs_on_each_bridge():
    a, _ = app()
    a._zigbee = client("aa:00", "bb:00", "cc:00", "dd:00")
    for d in a._zigbee._devices_by_ieee.values():
        d.model_id = "VZM31-SN"
    a._zigbee._devices_by_ieee["dd:00"].base_topic = "zigbee2mqtt-b"
    a._zigbee._inventory["zigbee2mqtt-b"] = {"dd:00"}
    a._config = lights_app.LightsConfig(circuits=[
        circuit("kitchen", "aa:00"), circuit("bedroom", "bb:00"),
        circuit("office", "cc:00"), circuit("bedroom_b", "dd:00", base="b")], schedule=[])
    a._healing_circuits, a._sync_tasks = set(), {}
    reads, checked, sleeps = [], [], []
    active = peak = 0
    yield_control = asyncio.sleep

    async def read(device, timeout):
        nonlocal active, peak
        name = device.friendly_name
        reads.append((name, timeout))
        if device.base_topic == "zigbee2mqtt-a":
            active += 1
            peak = max(peak, active)
            await yield_control(0)
            active -= 1
        return name not in {"bb:00", "cc:00"} or (name == "bb:00" and reads.count((name, 5)) == 2)

    async def heal(c, now):
        checked.append((c.id, len(reads)))
        return False

    def next_interval(minutes):
        sleeps.append(minutes * 60)
        return minutes * 60

    async def scenario():
        task = asyncio.create_task(a._health_loop())
        try:
            async with asyncio.timeout(1):
                while len(sleeps) != 2:
                    await asyncio.sleep(0)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    a._zigbee.is_device_responsive = read
    a._heal_circuit_if_needed = heal
    a._seconds_until_next_interval = next_interval
    asyncio.run(scenario())
    assert reads == [(i, 5) for i in ("bb:00", "aa:00", "dd:00", "cc:00", "bb:00", "cc:00")]
    assert peak == 2
    assert [entry for entry in checked if entry[0] != "bedroom_b"] == [("bedroom", 6), ("kitchen", 6)]
    assert [name for name, _ in checked].count("bedroom_b") == 1
    assert sleeps == [900, 900]


@pytest.mark.parametrize("stop", ["quiet", "bridge"])
def test_early_check_cannot_turn_off_after_quiet_hours_or_bridge_hold_begin(monkeypatch, stop):
    a, bedroom = app("bedroom")
    del a._reset_and_reconnect_circuit
    d = a._zigbee._devices_by_ieee[SWITCH]
    d.state.properties["state"] = "ON"
    writes = []
    d.model_id = "VZM31-SN"
    a._healing_circuits, a._sync_tasks = set(), {}
    a._is_within_quiet_hours = lambda t: stop == "quiet" and bool(writes)
    monkeypatch.setattr(zigbee_watchdog, "degraded", lambda base: stop == "bridge" and bool(writes))

    async def read(device, timeout):
        return True

    a._zigbee.is_device_responsive = read
    a._zigbee.get_group_by_id = lambda group: d

    async def write(device, key, value, **kwargs):
        writes.append((key, value))
        device.state.properties[key] = value
        device.state.update.set()
        device.state.update = asyncio.Event()

    a._zigbee.set_property = write
    asyncio.run(a._run_healthchecks("zigbee2mqtt-a", [bedroom], {bedroom.id}))
    assert writes == [("smartBulbMode", "Disabled"), ("smartBulbMode", "Smart Bulb Mode"), ("state", "ON")]
    writes.clear()
    assert not asyncio.run(a._reset_and_reconnect_circuit(circuit("shared", SWITCH), []))
    assert not writes


def test_a_hold_between_off_writes_turns_the_first_switch_back_on():
    a, _ = app()
    a._zigbee = client(BULB, SWITCH)
    first, second = a._zigbee._devices_by_ieee[BULB], a._zigbee._devices_by_ieee[SWITCH]
    writes = []

    async def write(device, key, value, **kwargs):
        writes.append((device.friendly_name, value))
        device.state.properties[key] = value
        device.state.update.set()
        device.state.update = asyncio.Event()

    a._zigbee.set_property = write
    assert not asyncio.run(a._power_cycle_switches([first, second], 1, lambda: not writes))
    assert writes == [(BULB, "OFF"), (BULB, "ON")]
