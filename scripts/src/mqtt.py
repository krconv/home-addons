import asyncio
import json
import logging
import os
import subprocess
import tempfile
import threading
import typing

import paho.mqtt.client

from . import utils


@utils.singleton
class MqttClient:
    _lock: asyncio.Lock = asyncio.Lock()
    _is_initialized: bool = False
    connection_id: object | None = None

    def __init__(self, logger: logging.Logger, addon_config: dict):
        self.logger = logger

        # Try to get MQTT config from addon options first
        if addon_config and all(key in addon_config for key in ["mqtt_host", "mqtt_username", "mqtt_password"]):
            self._broker_host = addon_config["mqtt_host"]
            self._broker_port = addon_config.get("mqtt_port", 1883)
            self._username = addon_config["mqtt_username"]
            self._password = addon_config["mqtt_password"]
        else:
            # Fall back to bashio services to get MQTT configuration
            mqtt_config = self._get_mqtt_config_from_bashio()
            self._broker_host = mqtt_config["host"]
            self._broker_port = int(mqtt_config["port"])
            self._username = mqtt_config["username"]
            self._password = mqtt_config["password"]

    async def initialize(self) -> None:
        if self._is_initialized:
            return

        async with self._lock:
            if self._is_initialized:
                return

            self.logger.info("Initializing MQTT client")
            self._client = paho.mqtt.client.Client()
            self._subscription_lock = threading.RLock()
            self._callbacks: dict[str, dict[typing.Callable, int]] = {}
            self._live_only: set[tuple[str, typing.Callable]] = set()
            self._connected = False
            self._connect_event = asyncio.Event()

            # Set up client callbacks
            self._client.on_connect = self._on_connect
            self._client.on_disconnect = self._on_disconnect
            self._client.on_message = self._on_message

            # Set up authentication
            self._client.username_pw_set(self._username, self._password)

            self._client.connect(self._broker_host, self._broker_port, 60)
            self._client.loop_start()

            # Wait for connection to be established (timeout after 10 seconds)
            try:
                await asyncio.wait_for(self._connect_event.wait(), 10)
            except TimeoutError:
                self.logger.error("Failed to connect to MQTT broker within timeout")
                raise ConnectionError("MQTT connection timeout")

            self._is_initialized = True

    def publish(self, topic: str, payload: dict, qos: int = 0, retain: bool = False):
        self.logger.debug(f"Publishing to MQTT topic {topic}: {payload}")

        error_code, _ = self._client.publish(topic, json.dumps(payload), qos, retain)
        if error_code != paho.mqtt.client.MQTT_ERR_SUCCESS:
            raise ConnectionError(f"Failed to publish to MQTT topic {topic}: {paho.mqtt.client.error_string(error_code)} ({error_code})")

    def subscribe(
        self, topic: str, callback: typing.Callable[[str, str], None], qos: int = 0, *, live_only: bool = False
    ):
        self.logger.debug(f"Subscribing to MQTT topic {topic}")
        with self._subscription_lock:
            callbacks = self._callbacks.get(topic, {})
            updated = {**callbacks, callback: qos}
            if self._connected and max(updated.values()) != max(callbacks.values(), default=-1):
                self._subscribe(topic, max(updated.values()))
            self._callbacks[topic] = updated
            if live_only:
                self._live_only.add((topic, callback))
            else:
                self._live_only.discard((topic, callback))

    def _subscribe(self, topic: str, qos: int):
        error_code, _ = self._client.subscribe(topic, qos)
        if error_code != paho.mqtt.client.MQTT_ERR_SUCCESS:
            raise ConnectionError(f"Failed to subscribe to {topic}: {paho.mqtt.client.error_string(error_code)}")

    def unsubscribe(self, topic: str, callback: typing.Callable[[str, str], None]):
        """Unsubscribe from MQTT topic."""
        self.logger.debug(f"Unsubscribing from MQTT topic {topic}")

        with self._subscription_lock:
            callbacks = self._callbacks.get(topic, {})
            if callback not in callbacks:
                return
            self._live_only.discard((topic, callback))
            remaining = callbacks.copy()
            del remaining[callback]
            if remaining:
                self._callbacks[topic] = remaining
                if self._connected and max(remaining.values()) < max(callbacks.values()):
                    self._subscribe(topic, max(remaining.values()))
            else:
                del self._callbacks[topic]
                if self._connected:
                    error_code, _ = self._client.unsubscribe(topic)
                    if error_code != paho.mqtt.client.MQTT_ERR_SUCCESS:
                        raise ConnectionError(f"Failed to unsubscribe from {topic}: {error_code}")

    def _on_connect(self, client, userdata, flags, error_code):
        """Callback for when client connects to broker."""
        if error_code == paho.mqtt.client.MQTT_ERR_SUCCESS:
            with self._subscription_lock:
                self.connection_id = object()
                self._connected = True
                # Paho starts a clean session. Recreate filters, not their callbacks.
                for topic, callbacks in self._callbacks.items():
                    try:
                        self._subscribe(topic, max(callbacks.values()))
                    except ConnectionError as e:
                        self.logger.error(str(e))
            self.logger.info("Connected to MQTT broker")
            self._connect_event.set()
        else:
            self.logger.error(f"Failed to connect to MQTT broker: {paho.mqtt.client.error_string(error_code)} ({error_code})")
            self._connect_event.set()

    def _on_disconnect(self, client, userdata, error_code):
        """Callback for when client disconnects from broker."""
        self.connection_id = None
        self._connected = False
        if error_code != paho.mqtt.client.MQTT_ERR_SUCCESS:
            self.logger.warning(f"Unexpected disconnection from MQTT broker: {paho.mqtt.client.error_string(error_code)} ({error_code})")
        else:
            self.logger.info("Disconnected from MQTT broker")


    def _on_message(self, client, userdata, msg):
        """Handle incoming MQTT messages."""
        topic = msg.topic
        payload = msg.payload.decode("utf-8")

        self.logger.debug(f"Received MQTT message on {topic}: {payload}")

        with self._subscription_lock:
            subscriptions = self._callbacks.copy()
            skip = self._live_only.copy() if msg.retain else set()
        for pattern, callbacks in subscriptions.items():
            if paho.mqtt.client.topic_matches_sub(pattern, topic):
                for callback in callbacks:
                    if (pattern, callback) in skip:
                        continue
                    try:
                        callback(topic, payload)
                    except Exception:
                        self.logger.exception(f"Error in callback for topic {topic}")

    @property
    def is_connected(self) -> bool:
        """Check if client is connected to broker."""
        return self._connected

    def _get_mqtt_config_from_bashio(self) -> dict:
        """When running in Home Assistant, we can query the Addon API for MQTT credentials"""
        script_content = """#!/usr/bin/with-contenv bashio
set -euo pipefail

# Get MQTT configuration using bashio services and output as JSON
MQTT_HOST=$(bashio::services mqtt "host")
MQTT_PORT=$(bashio::services mqtt "port")
MQTT_USER=$(bashio::services mqtt "username")
MQTT_PASSWORD=$(bashio::services mqtt "password")

# Basic validation to ensure discovery succeeded
if [ -z "${MQTT_HOST:-}" ] || [ -z "${MQTT_PORT:-}" ] || [ -z "${MQTT_USER:-}" ]; then
  bashio::log.error "Failed to retrieve MQTT service configuration via bashio"
  exit 1
fi

# Output as JSON to stdout
cat << EOF
{
    "host": "$MQTT_HOST",
    "port": $MQTT_PORT,
    "username": "$MQTT_USER",
    "password": "$MQTT_PASSWORD"
}
EOF"""

        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".sh", delete=False
            ) as temp_file:
                temp_file.write(script_content)
                temp_file.close()
                script_path = temp_file.name
                os.chmod(script_path, 0o755)

                try:
                    result = subprocess.run(
                        [script_path], capture_output=True, text=True, check=True
                    )
                except subprocess.CalledProcessError as e:
                    # Provide a descriptive error with stdout/stderr hints
                    msg_parts = [
                        "Bashio MQTT discovery failed.",
                        f"exit_code={e.returncode}",
                    ]
                    if e.stdout:
                        msg_parts.append(f"stdout={e.stdout.strip()}")
                    if e.stderr:
                        msg_parts.append(f"stderr={e.stderr.strip()}")

                    # Add common-cause guidance
                    hints = []
                    if not os.path.exists("/usr/bin/with-contenv"):
                        hints.append("not running in a Home Assistant base image (with-contenv missing)")
                    if not os.environ.get("SUPERVISOR_TOKEN"):
                        hints.append("SUPERVISOR_TOKEN not set (likely not under Supervisor)")
                    hints.append("MQTT add-on/service may be absent or not discovered by bashio")
                    hints.append(
                        "Provide mqtt_host/mqtt_port/mqtt_username/mqtt_password in add-on options (or options.local.json for dev) to bypass bashio"
                    )

                    hint_msg = "; ".join(hints)
                    raise RuntimeError("; ".join(msg_parts) + f"; hints: {hint_msg}") from e

                return json.loads(result.stdout)
        finally:
            try:
                os.unlink(script_path)
            except NameError:
                pass

    # File-based health reporting removed in favor of HTTP watchdog
