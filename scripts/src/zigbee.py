import asyncio
import datetime
import json
import logging
import random
import typing

import pydantic

from . import mqtt, utils


class ZigBeeDeviceState(pydantic.BaseModel):
    updated_at: datetime.datetime | None = None
    update: asyncio.Event = pydantic.Field(default_factory=asyncio.Event)

    properties: dict[str, typing.Any] = pydantic.Field(default_factory=dict)

    class Config:
        arbitrary_types_allowed = True


class ZigBeeDevice(pydantic.BaseModel):
    base_topic: str
    type: typing.Literal["Coordinator", "Router", "EndDevice", "Unknown"]
    ieee_address: str
    network_address: int
    friendly_name: str
    interview_completed: bool
    interviewing: bool
    supported: bool
    power_source: str | None = None
    manufacturer: str | None = None
    model_id: str | None = None
    software_build_id: str | None = None
    date_code: str | None = None

    state: ZigBeeDeviceState


class ZigBeeGroup(pydantic.BaseModel):
    base_topic: str
    id: int
    friendly_name: str
    members: list[str] = pydantic.Field(default_factory=list)  # "0x..." like ZigBeeDevice.ieee_address


def normalize_ieee(ieee: str) -> str:
    """Zigbee2MQTT's "0x00124b..." to this module's "00:12:4b:..." form."""
    ieee = ieee.replace("0x", "").lower()
    return ":".join(ieee[i : i + 2] for i in range(0, len(ieee), 2))


@utils.singleton
class ZigBeeClient:

    _lock = asyncio.Lock()
    _is_initialized: bool = False

    _mqtt: mqtt.MqttClient

    _base_topics: list[str]
    _devices_by_ieee: dict[str, ZigBeeDevice]
    _devices_ieees_by_friendly_name: dict[str, str]
    _groups_by_id: dict[str, ZigBeeGroup]
    _state_listeners: list[typing.Callable[[ZigBeeDevice, dict], None]]
    _groups_listeners: list[typing.Callable[[str], None]]

    def __init__(self, logger: logging.Logger, addon_config: dict):
        self.logger = logger
        self.addon_config = addon_config
        self._base_topics = addon_config["zigbee_base_topics"]
        self._state_listeners = []
        self._groups_listeners = []

    async def initialize(self) -> None:
        """Initialize the app and its components."""
        if self._is_initialized:
            return

        async with self._lock:
            if self._is_initialized:
                return

            self._mqtt = mqtt.MqttClient(self.logger, self.addon_config)
            await self._mqtt.initialize()

            self._devices_by_ieee = {}
            self._inventory: dict[str, set[str]] = {}
            self._devices_ieees_by_friendly_name = {}
            self._groups_by_id = {}

            for base_topic in self._base_topics:
                self.logger.info(f"Discovering devices for base topic {base_topic}")
                received_devices = asyncio.Event()
                self._mqtt.subscribe(
                    f"{base_topic}/bridge/devices",
                    self._on_devices_received(base_topic, received_devices),
                )
                try:
                    await asyncio.wait_for(received_devices.wait(), 10)
                except asyncio.TimeoutError:
                    self.logger.error(
                        "Failed to receive devices from MQTT within timeout"
                    )
                    raise TimeoutError("MQTT devices reception timeout")

                received_groups = asyncio.Event()
                self._mqtt.subscribe(
                    f"{base_topic}/bridge/groups",
                    self._on_groups_received(base_topic, received_groups),
                )
                try:
                    await asyncio.wait_for(received_groups.wait(), 10)
                except asyncio.TimeoutError:
                    self.logger.error(
                        "Failed to receive groups from MQTT within timeout"
                    )
                    raise TimeoutError("MQTT devices reception timeout")

                self._mqtt.subscribe(f"{base_topic}/+", self._on_state_received())

        self._is_initialized = True

    def _on_devices_received(self, base_topic: str, event: asyncio.Event):
        """Callback for receiving devices from MQTT."""

        def callback(topic: str, payload: str):
            try:
                data = json.loads(payload)
                inventory = set()
                for device in data:
                    ieee = device.get("ieee_address")
                    if ieee:
                        ieee = normalize_ieee(ieee)
                        inventory.add(ieee)
                        if ieee in self._devices_by_ieee:
                            for key, value in device.items():
                                self._devices_by_ieee[ieee].base_topic = base_topic
                                try:
                                    setattr(self._devices_by_ieee[ieee], key, value)
                                except ValueError:
                                    pass
                        else:
                            self._devices_by_ieee[ieee] = ZigBeeDevice(
                                base_topic=base_topic,
                                **device,
                                state=ZigBeeDeviceState(update=asyncio.Event()),
                            )
                        self._devices_ieees_by_friendly_name[
                            device["friendly_name"]
                        ] = ieee
                # The registry retains device objects for listeners after they leave.
                self._inventory[base_topic] = inventory
                event.set()
            except json.JSONDecodeError as e:
                self.logger.error(f"Error decoding JSON from {topic}: {e}")

        return callback

    def _on_groups_received(self, base_topic: str, event: asyncio.Event):
        def callback(topic: str, payload: str):
            """Callback for receiving devices from MQTT."""
            try:
                data = json.loads(payload)
                # The retained list is complete, so a group missing from it was removed.
                groups = {
                    key: group
                    for key, group in self._groups_by_id.items()
                    if group.base_topic != base_topic
                }
                for group in data:
                    groups[f"{base_topic[-1]}-{group['id']}"] = ZigBeeGroup(
                        base_topic=base_topic,
                        id=group["id"],
                        friendly_name=group["friendly_name"],
                        members=sorted(
                            {m["ieee_address"].lower() for m in group.get("members", [])}
                        ),
                    )
                self._groups_by_id = groups
                event.set()
            except json.JSONDecodeError as e:
                self.logger.error(f"Error decoding JSON from {topic}: {e}")
                return
            for listener in self._groups_listeners:
                try:
                    listener(base_topic)
                except Exception as e:
                    self.logger.error(f"Error in groups listener for {base_topic}: {e}")

        return callback

    def _on_state_received(self):
        def callback(topic: str, payload: str):
            """Callback for receiving device state updates."""
            try:
                friendly_name = topic.split("/")[-1]
                if friendly_name not in self._devices_ieees_by_friendly_name:
                    return

                ieee = self._devices_ieees_by_friendly_name[friendly_name]
                device = self._devices_by_ieee[ieee]
                data = json.loads(payload)
                update = device.state.update
                device.state.properties = device.state.properties | data
                device.state.updated_at = datetime.datetime.now()
                device.state.update = asyncio.Event()
                update.set()

                for listener in self._state_listeners:
                    try:
                        listener(device, data)
                    except Exception as e:
                        self.logger.error(
                            f"Error in state listener for {device.friendly_name}: {e}"
                        )
            except json.JSONDecodeError as e:
                self.logger.error(f"Error decoding JSON from {topic}: {e}")

        return callback

    def add_state_listener(
        self, callback: typing.Callable[[ZigBeeDevice, dict], None]
    ) -> None:
        """Register a callback invoked on every device state report.

        Called from the MQTT client thread, not the asyncio loop.
        """
        self._state_listeners.append(callback)

    def add_groups_listener(self, callback: typing.Callable[[str], None]) -> None:
        """Register a callback invoked with the base topic whenever its group list is published.

        Called from the MQTT client thread, not the asyncio loop.
        """
        self._groups_listeners.append(callback)

    def get_device_by_ieee(self, ieee: str) -> ZigBeeDevice:
        """Get a ZigBee device by its IEEE address."""
        return self._devices_by_ieee[ieee]

    def missing_ieees(self, ieees: list[str]) -> list[str]:
        """The IEEE addresses not on any bridge (left the network or removed from Zigbee2MQTT)."""
        return [ieee for ieee in ieees if ieee not in self._devices_by_ieee]

    async def wait_for_devices(self, ieees: list[str], timeout: int = 120) -> list[str]:
        """Wait for devices to (re)join a bridge; returns the ones still missing.

        The bridge/devices subscription stays live, so a rejoined device lands in the registry on its own.
        """
        end = datetime.datetime.now() + datetime.timedelta(seconds=timeout)
        while (missing := self.missing_ieees(ieees)) and datetime.datetime.now() < end:
            await asyncio.sleep(5)
        return missing

    def get_devices_by_ieee(self, ieees: list[str]) -> list[ZigBeeDevice]:
        """Get the known ZigBee devices among these IEEE addresses; missing ones are logged and skipped."""
        missing = [ieee for ieee in ieees if ieee not in self._devices_by_ieee]
        if missing:
            self.logger.warning(f"Devices not on any bridge, skipping: {missing}")
        return [self._devices_by_ieee[ieee] for ieee in ieees if ieee in self._devices_by_ieee]

    def probe_target(self, base: str, ieee: str) -> ZigBeeDevice | None:
        """Only count misses if a reply on this topic would actually reach this device."""
        device = self._devices_by_ieee.get(ieee)
        if (ieee not in self._inventory.get(base, ()) or not device
                or device.base_topic != base or not device.supported
                or device.interviewing or not device.interview_completed
                or not device.friendly_name or "/" in device.friendly_name
                or self.get_device_by_friendly_name(device.friendly_name) is not device):
            return None
        if any(other is not device and other.friendly_name == device.friendly_name
               for other in list(self._devices_by_ieee.values())):
            return None
        return device

    def get_device_by_friendly_name(self, friendly_name: str) -> ZigBeeDevice | None:
        """Get a ZigBee device by its friendly name."""
        ieee = self._devices_ieees_by_friendly_name.get(friendly_name)
        if ieee:
            return self._devices_by_ieee.get(ieee)
        return None

    def get_group_by_id(self, group_id: str) -> ZigBeeGroup:
        """Get a ZigBee group by its ID."""
        return self._groups_by_id[group_id]

    async def set_property(
        self,
        device: ZigBeeDevice | ZigBeeGroup,
        property: str,
        value: typing.Any,
        *,
        transition: int = 0,
    ) -> None:
        data: typing.Any = None
        if property == "brightness":
            data = {
                "command": {
                    "cluster": "genLevelCtrl",
                    "command": "moveToLevel",
                    "payload": {
                        "level": value,
                        "transtime": transition * 10 if transition else 0,
                    },
                }
            }
        elif property == "color_temp":
            data = {
                "command": {
                    "cluster": "lightingColorCtrl",
                    "command": "moveToColorTemp",
                    "payload": {
                        "colortemp": value,
                        "transtime": transition * 10 if transition else 0,
                    },
                }
            }
        else:
            data = {
                property: value,
            }

        self._mqtt.publish(f"{device.base_topic}/{device.friendly_name}/set", data)
        self._mqtt.publish(
            f"{device.base_topic}/{device.friendly_name}/get", {property: ""}
        )

    async def set_properties(
        self, device: ZigBeeDevice | ZigBeeGroup, payload: dict[str, typing.Any]
    ) -> None:
        """Set several properties in one zigbee2mqtt message."""
        self._mqtt.publish(f"{device.base_topic}/{device.friendly_name}/set", payload)
        for property in payload:
            # transition modifies the set; it is not a readable attribute.
            if property == "transition":
                continue
            self._mqtt.publish(
                f"{device.base_topic}/{device.friendly_name}/get", {property: ""}
            )

    async def set_and_verify_property(
        self,
        device: ZigBeeDevice,
        property: str,
        value: typing.Any,
        *,
        transition: int = 0,
        can_write: typing.Callable[[], bool] | None = None,
    ):
        """Set a property on a device and verify it was set correctly."""
        for _ in range(3):
            if can_write is not None and not can_write():
                return False
            update = device.state.update
            await self.set_property(device, property, value, transition=transition)
            for _ in range(10):
                try:
                    await asyncio.wait_for(update.wait(), 1)
                    break
                except asyncio.TimeoutError:
                    self._mqtt.publish(
                        f"{device.base_topic}/{device.friendly_name}/get", {"state": ""}
                    )

            if not update.is_set():
                self.logger.error(
                    f"Failed to set {property} on {device.friendly_name} within timeout"
                )
                continue

            if (
                property in device.state.properties
                and device.state.properties[property] == value
            ):
                return True

        return False

    async def get_ungrouped_devices(
        self,
        group: ZigBeeGroup,
        devices_to_check: list[ZigBeeDevice],
    ) -> list[ZigBeeDevice]:
        updates = [(device, device.state.update) for device in devices_to_check]
        ungrouped_devices: list[ZigBeeDevice] = []

        for attempt in range(24):
            self._mqtt.publish(
                f"{group.base_topic}/{group.friendly_name}/get", {"state": ""}
            )

            ungrouped_devices = [
                devices_to_check[i]
                for i, updated in enumerate(
                    await asyncio.gather(
                        *[self._wait_for(update, 5) for _, update in updates]
                    )
                )
                if not updated
            ]

            if not ungrouped_devices:
                return []

        self.logger.warning(
            f"Devices did not respond to group {group.friendly_name} after {attempt + 1} attempts: {','.join([d.friendly_name for d in ungrouped_devices])}"
        )
        return ungrouped_devices

    async def get_unresponsive_devices(
        self, devices_to_check: list[ZigBeeDevice], timeout: int = 120
    ) -> list[ZigBeeDevice]:
        return [
            devices_to_check[i]
            for i, responsive in enumerate(
                await asyncio.gather(
                    *[
                        self.is_device_responsive(device, timeout=timeout)
                        for device in devices_to_check
                    ]
                )
            )
            if not responsive
        ]

    async def is_device_responsive(
        self, device: ZigBeeDevice, timeout: int = 120
    ) -> bool:
        update = device.state.update

        end = datetime.datetime.now() + datetime.timedelta(seconds=timeout)
        attempt = 0
        while datetime.datetime.now() < end:
            attempt += 1
            self._mqtt.publish(
                f"{device.base_topic}/{device.friendly_name}/get", {"state": ""}
            )

            if await self._wait_for(update, 5):
                return True
            if timeout <= 5:
                break

        self.logger.warning(
            f"Device {device.friendly_name} is unresponsive after {attempt} attempts"
        )
        return False

    async def permit_join(self, device: ZigBeeDevice, duration: int = 60) -> bool:
        return await self._send_bridge_request(
            device.base_topic,
            "permit_join",
            {
                "time": duration,
                "device": device.friendly_name,
            },
        )

    async def add_to_group(self, device: ZigBeeDevice, group: ZigBeeGroup) -> bool:
        return await self.add_group_member(
            device.base_topic, group.friendly_name, device.friendly_name
        )

    async def create_group(self, base_topic: str, name: str) -> bool:
        return await self._send_bridge_request(
            base_topic, "group/add", {"friendly_name": name}
        )

    async def set_group_options(self, base_topic: str, name: str, options: dict) -> bool:
        return await self._send_bridge_request(
            base_topic, "group/options", {"id": name, "options": options}
        )

    async def add_group_member(self, base_topic: str, group: str, device: str) -> bool:
        """`device` is a friendly name or a "0x..." IEEE address."""
        return await self._send_bridge_request(
            base_topic, "group/members/add", {"group": group, "device": device}
        )

    async def remove_group_member(self, base_topic: str, group: str, device: str) -> bool:
        """`device` is a friendly name or a "0x..." IEEE address."""
        return await self._send_bridge_request(
            base_topic, "group/members/remove", {"group": group, "device": device}
        )

    async def _send_bridge_request(
        self, base_topic: str, topic: str, payload: dict
    ) -> bool:
        loop = asyncio.get_running_loop()
        for attempt in range(3):
            responded = asyncio.Event()
            transaction = random.randint(1000, 9999)

            def on_response(response_topic: str, response: str):
                data = json.loads(response)
                if data.get("transaction") != transaction:
                    return
                if data.get("status") == "error":
                    self.logger.warning(
                        f"Zigbee2MQTT {base_topic} {topic} {payload} failed: {data.get('error')}"
                    )
                # Runs on the MQTT client thread; Event.set alone wouldn't wake the loop.
                loop.call_soon_threadsafe(responded.set)

            self._mqtt.subscribe(
                f"{base_topic}/bridge/response/{topic}",
                on_response,
            )

            try:
                self._mqtt.publish(
                    f"{base_topic}/bridge/request/{topic}",
                    payload | {"transaction": transaction},
                )

                if not await self._wait_for(responded, 15):
                    continue

            finally:
                self._mqtt.unsubscribe(
                    f"{base_topic}/bridge/response/{topic}", on_response
                )

            return True
        return False

    async def _wait_for(self, event: asyncio.Event, timeout: int = 10) -> bool:
        """Wait for an update event with a timeout."""
        try:
            await asyncio.wait_for(event.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False
