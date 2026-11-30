"""Read-only boiler water temperature sensors."""
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import PERCENTAGE, UnitOfPressure, UnitOfTemperature
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory

from .const import DOMAIN


SENSORS = (
    ("current_temperature", "heating_water_temperature", "Heating water temperature"),
    ("dhw_current_temperature", "domestic_hot_water_temperature", "Domestic hot water temperature"),
    ("room_temperature", "room_temperature", "Room temperature"),
    ("room_target_temperature", "room_target_temperature", "Room target"),
    ("room_base_target_temperature", "room_base_target_temperature", "Room base target"),
    ("room_override_target_temperature", "room_override_target_temperature", "Room saved override target"),
    ("heating_modulation", "heating_modulation", "Heating modulation"),
    ("water_pressure", "water_pressure", "Water pressure"),
    ("boiler_error_code", "boiler_error_code", "Boiler error code"),
    ("gateway_wifi_signal", "gateway_wifi_signal", "Gateway Wi-Fi signal"),
    ("gateway_firmware", "gateway_firmware", "Gateway firmware"),
    ("boiler_model", "boiler_model", "Boiler model"),
    ("boiler_serial", "boiler_serial", "Boiler serial number"),
)
ROOM_STATE_KEYS = {"room_temperature", "room_target_temperature",
                   "room_base_target_temperature", "room_override_target_temperature"}


async def async_setup_entry(hass, entry, async_add_entities):
    children = [child for child in entry.data["device"].get("child_devices", [])
                if isinstance(child, dict) and isinstance(child.get("sdid"), str)
                and child["sdid"]]
    if len(children) <= 1:
        async_add_entities([FerroliWaterSensor(hass, entry, *description)
                            for description in SENSORS])
        return
    entities = [
        FerroliWaterSensor(hass, entry, *description)
        for description in SENSORS
        if description[0] not in ROOM_STATE_KEYS
    ]
    for child in children:
        entities.extend(
            FerroliWaterSensor(hass, entry, *description,
                               zone_sdid=child["sdid"], zone_count=len(children))
            for description in SENSORS
            if description[0] in ROOM_STATE_KEYS
        )
    async_add_entities(entities)


class FerroliWaterSensor(SensorEntity):
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_has_entity_name = True

    def __init__(self, hass, entry, state_key, unique_suffix, name,
                 zone_sdid=None, zone_count=1):
        self.hass = hass
        self.entry = entry
        self.runtime = hass.data[DOMAIN][entry.entry_id]
        self.state_key = state_key
        self.zone_sdid = zone_sdid
        self._attr_name = name
        if state_key == "heating_modulation":
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_device_class = None
            self._attr_state_class = SensorStateClass.MEASUREMENT
        elif state_key == "water_pressure":
            self._attr_native_unit_of_measurement = UnitOfPressure.BAR
            self._attr_device_class = SensorDeviceClass.PRESSURE
            self._attr_state_class = SensorStateClass.MEASUREMENT
        elif state_key in ("boiler_error_code", "gateway_wifi_signal", "gateway_firmware",
                           "boiler_model", "boiler_serial"):
            self._attr_native_unit_of_measurement = None
            self._attr_device_class = None
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        elif state_key in ("current_temperature", "dhw_current_temperature", "room_temperature"):
            self._attr_state_class = SensorStateClass.MEASUREMENT
        device = entry.data["device"]
        suffix = f"_{zone_sdid}" if zone_sdid else ""
        base_unique_id = f"{device.get('slug')}_{unique_suffix}"
        self._attr_unique_id = base_unique_id + suffix
        if state_key.startswith("dhw_"):
            self._attr_device_info = {
                "identifiers": {(DOMAIN, f"{device.get('slug')}_dhw")},
                "name": "Agua caliente sanitaria (ACS)",
                "manufacturer": "Ferroli",
            }
        else:
            identifier = str(device.get("slug"))
            if zone_sdid:
                identifier = f"{identifier}_{zone_sdid}"
            self._attr_device_info = {
                "identifiers": {(DOMAIN, identifier)},
                "name": "Calefacción" if not zone_sdid else f"Calefacción ({zone_sdid})",
                "manufacturer": "Ferroli",
            }
        self._attr_native_value = None
        self._attr_available = False

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(
            self.hass, f"{DOMAIN}_{self.entry.entry_id}_update", self._handle_update))
        self._handle_update(self.runtime.get_thermostat_state(self.zone_sdid)
                            if self.zone_sdid else self.runtime.state)

    @callback
    def _handle_update(self, state):
        if self.zone_sdid:
            state = self.runtime.get_thermostat_state(self.zone_sdid)
        value = state.get(self.state_key)
        valid = isinstance(value, (int, float)) and not isinstance(value, bool)
        if self.state_key in ("boiler_error_code", "gateway_firmware",
                              "boiler_model", "boiler_serial"):
            valid = isinstance(value, str) and bool(value)
        self._attr_available = valid
        self._attr_native_value = value if self._attr_available else None
        self.async_write_ha_state()
