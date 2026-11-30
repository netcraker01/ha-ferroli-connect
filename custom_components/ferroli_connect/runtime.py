"""Cloud MQTT runtime. Configuration and topic names are validated, never guessed."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

import aiomqtt
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util.ssl import client_context

from .api import FerroliApi
from .codec import (
    decode_boiler_telemetry,
    decode_thermostat_telemetry,
    parse_boiler_error,
    parse_boiler_points,
    parse_thermostat_points,
    query_packet,
    thermostat_manual_temperature_flag,
)
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

BOILER_TELEMETRY_TIMEOUT = 15 * 60
BOILER_STATE_KEYS = (
    "relay_open",
    "target_temperature",
    "heating_water_target_temperature",
    "current_temperature",
    "dhw_current_temperature",
    "dhw_target_temperature",
    "heating_modulation",
    "heating_active",
    "water_pressure",
    "winter_summer_mode",
    "burner_active",
    "dhw_active",
    "device_error_raw",
    "error_info_raw",
    "boiler_error_code",
)


def _render(template: str, product: str, device: str, client_id: str) -> str:
    result = (template.replace("{product_code}", product).replace("{device_code}", device)
              .replace("{app_client_id}", client_id))
    if not result or "{" in result or "}" in result:
        raise ValueError("MQTT topic template has unsupported placeholders")
    return result


class FerroliRuntime:
    def __init__(self, hass, entry, on_update: Callable[[dict], None]) -> None:
        self.hass = hass
        self.entry = entry
        self.on_update = on_update
        self.state: dict = {}
        self._task: asyncio.Task | None = None
        self._stopped = False
        self._message_id = 0
        self._client = None
        self._last_boiler_packet = None
        self._watchdog_task: asyncio.Task | None = None
        self._gateway_task: asyncio.Task | None = None
        self._boiler_points_task: asyncio.Task | None = None
        self._boiler_info_loaded = False
        self._thermostat_tasks: dict[str, asyncio.Task] = {}
        self._api = FerroliApi(async_get_clientsession(hass), entry.data["token"])
        self._thermostat_control_lock = asyncio.Lock()
        self._thermostat_manual_temp_flag = thermostat_manual_temperature_flag(
            entry.data.get("device"))
        self._thermostat_children = {
            child["sdid"]: child for child in entry.data.get("device", {}).get("child_devices", [])
            if isinstance(child, dict) and isinstance(child.get("sdid"), str) and child["sdid"]
        }
        self._thermostat_states: dict[str, dict] = {
            sdid: {} for sdid in self._thermostat_children
        }
        self._boiler_control_lock = asyncio.Lock()
        self._boiler_control_waiter: tuple[str, float, asyncio.Event] | None = None

    async def start(self) -> None:
        await self._api.current_user()
        mqtt_token, config = await self._api.mqtt_config()
        device = self.entry.data["device"]
        if not all(device.get(key) for key in ("product_code", "device_code")):
            raise ValueError("Selected device lacks product_code/device_code")
        topics = config.get("topic", {})
        one = topics.get("1", {})
        two = topics.get("2", {})
        status_tpl, message_tpl, publish_tpl = one.get("DEV_REALT"), one.get("FROM_DEV"), two.get("TO_DEV")
        if not all(isinstance(v, str) and v for v in (status_tpl, message_tpl, publish_tpl)):
            raise ValueError("MQTT config is missing required dynamic topic templates")
        product, code = device["product_code"], device["device_code"]
        mqtt_user = f"{mqtt_token['user_slug']}$of${mqtt_token['app_code']}"
        self._client_id = f"{int(time.time() * 1000)}_{mqtt_user}"
        self._topics = {_render(status_tpl, product, code, self._client_id),
                        _render(message_tpl, product, code, self._client_id)}
        self._publish_topic = _render(publish_tpl, product, code, self._client_id)
        self._broker = {
            "hostname": config["domain"], "port": int(config["ssl_port"]),
            "username": mqtt_user,
            "password": mqtt_token["token"].encode("utf-8"),
            "tls_context": client_context(),
            "identifier": self._client_id,
        }
        children = device.get("child_devices", [])
        if not isinstance(children, list):
            children = []
        if self._thermostat_children and device.get("device_code"):
            for sdid in self._thermostat_children:
                task = asyncio.create_task(
                    self._poll_thermostat(sdid),
                    name=f"ferroli-thermostat-{self.entry.entry_id}-{sdid}")
                task.add_done_callback(self._log_unexpected_task_exit)
                self._thermostat_tasks[sdid] = task
        self._task = asyncio.create_task(self._listen(), name=f"ferroli-{self.entry.entry_id}")
        self._task.add_done_callback(self._log_unexpected_task_exit)
        self._watchdog_task = asyncio.create_task(
            self._watch_boiler_telemetry(), name=f"ferroli-watchdog-{self.entry.entry_id}")
        self._gateway_task = asyncio.create_task(
            self._poll_gateway_metadata(), name=f"ferroli-gateway-{self.entry.entry_id}")
        self._boiler_points_task = asyncio.create_task(
            self._poll_boiler_points(), name=f"ferroli-boiler-points-{self.entry.entry_id}")

    @staticmethod
    def _log_unexpected_task_exit(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            _LOGGER.error("Ferroli background task stopped unexpectedly (%s)",
                          type(error).__name__)

    async def _listen(self) -> None:
        delay = 1
        while not self._stopped:
            try:
                async with aiomqtt.Client(**self._broker) as client:
                    self._client = client
                    self._last_boiler_packet = time.monotonic()
                    _LOGGER.info("Ferroli MQTT connected")
                    for topic in self._topics:
                        await client.subscribe(topic, qos=2)
                    _LOGGER.info("Ferroli MQTT status subscriptions acknowledged")
                    await client.publish(self._publish_topic,
                                         query_packet(msg_id=self.next_message_id()),
                                         qos=1)
                    _LOGGER.info("Ferroli status query published (packet type 1)")
                    delay = 1
                    async for message in client.messages:
                        payload = bytes(message.payload)
                        packet_type = int.from_bytes(payload[:2], "big") if len(payload) >= 2 else None
                        _LOGGER.debug("Ferroli MQTT packet received: type=%s bytes=%d",
                                      packet_type, len(payload))
                        try:
                            update = await self._record_mqtt_packet(payload)
                        except ValueError:
                            _LOGGER.debug("Ignoring unrecognized Ferroli MQTT packet: type=%s bytes=%d",
                                          packet_type, len(payload))
                            continue
                        _LOGGER.debug("Ferroli telemetry decoded: fields=%s", tuple(update))
                        self.on_update(dict(self.state))
                    self._client = None
            except asyncio.CancelledError:
                raise
            except (aiomqtt.MqttError, OSError, TimeoutError) as err:
                self._client = None
                if self._stopped:
                    break
                _LOGGER.warning("Ferroli MQTT connection failed (%s); retrying",
                                type(err).__name__)
                try:
                    renewed, _ = await self._api.mqtt_config()
                    if not all(renewed.get(key) for key in ("token", "user_slug", "app_code")):
                        raise ValueError("MQTT token response is incomplete")
                    self._broker["password"] = renewed["token"].encode("utf-8")
                except Exception:
                    # Keep retrying with the last valid token during transient cloud outages.
                    pass
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    def get_thermostat_state(self, sdid: str) -> dict:
        return dict(self._thermostat_states.get(sdid, {}))

    def _mirror_single_thermostat_state(self) -> None:
        if len(self._thermostat_states) != 1:
            return
        state = next(iter(self._thermostat_states.values()))
        for key in ("room_temperature", "room_target_temperature",
                    "room_base_target_temperature", "room_override_target_temperature",
                    "room_mode", "room_manual_target_temperature"):
            if key in state:
                self.state[key] = state[key]
            else:
                self.state.pop(key, None)

    async def _poll_thermostat(self, sdid: str) -> None:
        delay = 1
        while not self._stopped:
            try:
                result = await self._api.thermostat_points(
                    str(self.entry.data["device"]["device_code"]), sdid)
                update = parse_thermostat_points(
                    result,
                    manual_temp_flag=thermostat_manual_temperature_flag(
                        self.entry.data.get("device"), sdid))
                self._thermostat_states[sdid] = update
                self._mirror_single_thermostat_state()
                self.on_update(dict(self.state))
                delay = 60
            except asyncio.CancelledError:
                raise
            except Exception as err:
                self._thermostat_states[sdid].pop(
                    "room_override_target_temperature", None)
                self._thermostat_states[sdid].clear()
                self._mirror_single_thermostat_state()
                self.on_update(dict(self.state))
                _LOGGER.warning("Ferroli thermostat poll failed (%s)", type(err).__name__)
                delay = min(max(delay * 2, 2), 60)
            await asyncio.sleep(delay)

    async def publish(self, payload: bytes) -> None:
        if self._client is None:
            raise RuntimeError("Ferroli MQTT is not connected")
        await self._client.publish(self._publish_topic, payload, qos=1)

    async def _record_boiler_packet(self, payload: bytes) -> dict:
        """Update telemetry and notify only for a decoded type-3 response."""
        update = decode_boiler_telemetry(payload)
        self._last_boiler_packet = time.monotonic()
        self.state.update(update)
        waiter = self._boiler_control_waiter
        if waiter and update.get(waiter[0]) == waiter[1]:
            waiter[2].set()
        return update

    async def _poll_gateway_metadata(self) -> None:
        """Refresh gateway metadata such as Wi-Fi signal and firmware."""
        user_slug = str(self.entry.data.get("user_slug", ""))
        device_slug = str(self.entry.data["device"].get("slug", ""))
        delay = 300
        while not self._stopped:
            try:
                metadata = await self._api.gateway_info(user_slug, device_slug)
                if not isinstance(metadata, dict):
                    raise ValueError("Gateway info response is not an object")
                if "wifiSignal" in metadata:
                    self.state["gateway_wifi_signal"] = metadata["wifiSignal"]
                version = metadata.get("version")
                if isinstance(version, dict):
                    self.state["gateway_firmware"] = (
                        version.get("wifi_software") or version.get("mcu_software"))
                self.on_update(dict(self.state))
                delay = 300
            except asyncio.CancelledError:
                raise
            except Exception as err:
                _LOGGER.warning("Ferroli gateway metadata poll failed (%s)",
                                type(err).__name__)
                delay = min(max(delay * 2, 300), 1800)
            await asyncio.sleep(delay)

    async def _poll_boiler_points(self) -> None:
        """Poll REST boiler points as a fallback and metadata source."""
        slug = str(self.entry.data["device"].get("slug", ""))
        delay = 60
        while not self._stopped:
            try:
                if not self._boiler_info_loaded:
                    info = await self._api.boiler_info(slug)
                    if not isinstance(info, dict):
                        raise ValueError("Boiler info response is not an object")
                    self.state["boiler_info"] = info
                    if isinstance(info.get("model"), str):
                        self.state["boiler_model"] = info["model"]
                    if isinstance(info.get("sn"), str):
                        self.state["boiler_serial"] = info["sn"]
                    self._boiler_info_loaded = True
                update = parse_boiler_points(await self._api.boiler_points(slug))
                if update:
                    self.state.update(update)
                    error = parse_boiler_error(
                        self.state.get("device_error_raw"),
                        self.state.get("error_info_raw"))
                    if error and error.get("display") is not None:
                        self.state["boiler_error_code"] = error["display"]
                    self.on_update(dict(self.state))
                delay = 60
            except asyncio.CancelledError:
                raise
            except Exception as err:
                _LOGGER.warning("Ferroli boiler REST poll failed (%s)",
                                type(err).__name__)
                delay = min(max(delay * 2, 60), 300)
            await asyncio.sleep(delay)

    async def _watch_boiler_telemetry(self) -> None:
        """Invalidate stale boiler state and force the MQTT context to reconnect."""
        while not self._stopped:
            await asyncio.sleep(60)
            if self._client is None or self._last_boiler_packet is None:
                continue
            age = time.monotonic() - self._last_boiler_packet
            if age <= BOILER_TELEMETRY_TIMEOUT:
                continue
            for key in BOILER_STATE_KEYS:
                self.state.pop(key, None)
            self.on_update(dict(self.state))
            _LOGGER.warning("Ferroli MQTT telemetry stale for %.0f seconds; reconnecting",
                            age)
            client = self._client
            self._last_boiler_packet = None
            await client.__aexit__(None, None, None)

    async def _record_mqtt_packet(self, payload: bytes) -> dict:
        """Route boiler and thermostat frames without mixing their state."""
        try:
            return await self._record_boiler_packet(payload)
        except ValueError as boiler_error:
            sdid, update = decode_thermostat_telemetry(
                payload, self.entry.data.get("device"))
            if sdid not in self._thermostat_states:
                raise boiler_error
            self._thermostat_states[sdid].update(update)
            return update

    async def control_boiler_setpoint(self, payload: bytes, *, state_key: str,
                                      expected_value: float) -> None:
        """Publish a boiler target and require the matching MQTT telemetry echo."""
        async with self._boiler_control_lock:
            event = asyncio.Event()
            self._boiler_control_waiter = (state_key, expected_value, event)
            try:
                for attempt in range(3):
                    if attempt:
                        await asyncio.sleep(1)
                    await self.publish(payload)
                    try:
                        await asyncio.wait_for(event.wait(), timeout=1)
                        return
                    except TimeoutError:
                        continue
                self.state.pop(state_key, None)
                self.on_update(dict(self.state))
                raise RuntimeError("Ferroli setpoint write was not confirmed by telemetry")
            finally:
                self._boiler_control_waiter = None

    async def control_thermostat(self, payload: bytes, *, expected_mode: int,
                                  sdid: str,
                                  expected_temperature: float | None = None) -> None:
        """Publish one explicit command, then require REST readback without optimistic state."""
        async with self._thermostat_control_lock:
            await self.publish(payload)
            for attempt in range(3):
                if attempt:
                    await asyncio.sleep(1)
                points = parse_thermostat_points(
                    await self._api.thermostat_points(
                        str(self.entry.data["device"]["device_code"]), sdid),
                    manual_temp_flag=thermostat_manual_temperature_flag(
                        self.entry.data.get("device"), sdid))
                confirmed = points.get("room_mode") == expected_mode
                if expected_temperature is not None:
                    confirmed = confirmed and points.get("room_manual_target_temperature") == expected_temperature
                if confirmed:
                    self._thermostat_states[sdid] = points
                    self._mirror_single_thermostat_state()
                    self.on_update(dict(self.state))
                    return
            raise RuntimeError("Thermostat command was published but readback did not confirm it")

    def next_message_id(self) -> int:
        self._message_id = self._message_id % 255 + 1
        return self._message_id

    async def close(self) -> None:
        self._stopped = True
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self._watchdog_task:
            self._watchdog_task.cancel()
            await asyncio.gather(self._watchdog_task, return_exceptions=True)
        for task in (self._gateway_task, self._boiler_points_task):
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        for task in self._thermostat_tasks.values():
            task.cancel()
        if self._thermostat_tasks:
            await asyncio.gather(*self._thermostat_tasks.values(), return_exceptions=True)
        self._client = None
