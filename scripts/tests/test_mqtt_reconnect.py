import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import mqtt, zigbee_watchdog


@pytest.fixture
def client(monkeypatch):
    cls = next(c.cell_contents for c in mqtt.MqttClient.__closure__ if isinstance(c.cell_contents, type))
    client = cls(logging.getLogger("test"), {"mqtt_host": "localhost", "mqtt_username": "", "mqtt_password": ""})
    broker = Mock()
    broker.subscribe.return_value = broker.unsubscribe.return_value = (0, 1)
    broker.loop_start.side_effect = lambda: broker.on_connect(broker, None, {}, 0)
    monkeypatch.setattr(mqtt.paho.mqtt.client, "Client", lambda: broker)
    asyncio.run(client.initialize())
    return client


def test_reconnect_restores_each_filter_once_before_retained_bridge_state(client):
    broker = client._client
    base = "zigbee2mqtt-a"
    topic = f"{base}/bridge/state"
    watch = zigbee_watchdog.ZigbeeWatchdogApp.__new__(zigbee_watchdog.ZigbeeWatchdogApp)
    watch._clock, watch._mqtt = lambda: 10, client
    health = zigbee_watchdog.Health()
    watch.health = {base: health}
    client.subscribe(topic, watch._on_bridge_state(SimpleNamespace(base_topic=base)), qos=1)
    callback = Mock()
    client.subscribe(topic, callback, qos=1)
    client.subscribe(f"{base}/+", callback, qos=2)
    old = client.connection_id
    broker.on_disconnect(broker, None, 1)
    assert client.connection_id is None
    broker.subscribe.reset_mock()
    broker.on_connect(broker, None, {}, 0)
    assert [c.args for c in broker.subscribe.call_args_list] == [(topic, 1), (f"{base}/+", 2)]
    broker.on_message(broker, None, SimpleNamespace(topic=topic, payload=b'{"state":"online"}', retain=True))
    callback.assert_called_once_with(topic, '{"state":"online"}')
    assert health.connection_id is client.connection_id and client.connection_id is not old
    assert health.bridge_session is not None


def test_offline_hint_ignores_retained_replay_but_normal_subscriber_receives_it(client):
    broker = client._client
    normal, live = Mock(), Mock()
    client.subscribe("+/availability", normal)
    client.subscribe("+/availability", live, live_only=True)
    msg = SimpleNamespace(topic="lamp/availability", payload=b"offline", retain=True)
    broker.on_message(broker, None, msg)
    msg.retain = False
    broker.on_message(broker, None, msg)
    live.assert_called_once_with("lamp/availability", "offline")
    assert normal.call_count == 2


def test_reconnect_does_not_restore_removed_callbacks(client):
    broker = client._client
    first, second = Mock(), Mock()
    client.subscribe("shared", first)
    client.subscribe("shared", second)
    client.unsubscribe("shared", first)
    broker.unsubscribe.assert_not_called()
    broker.on_message(broker, None, SimpleNamespace(topic="shared", payload=b"ok", retain=False))
    first.assert_not_called()
    second.assert_called_once()
    client.unsubscribe("shared", second)
    client.unsubscribe("shared", second)
    broker.unsubscribe.assert_called_once_with("shared")
    client.subscribe("temporary", first)
    broker.on_disconnect(broker, None, 1)
    client.unsubscribe("temporary", first)
    broker.subscribe.reset_mock()
    broker.on_connect(broker, None, {}, 0)
    broker.subscribe.assert_not_called()
