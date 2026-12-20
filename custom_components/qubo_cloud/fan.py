"""Fan platform for Qubo air purifiers."""

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN


SPEEDS = ("1", "2", "3")
PRESET_MODES = ("Auto", "Manual", "Sleep", "QSensAI")


async def async_setup_entry(hass, entry, async_add_entities):
    """Create a fan entity for each discovered purifier."""
    hubs = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([QuboPurifierFan(hub) for hub in hubs if hub.device_type == "purifier"])


class QuboPurifierFan(FanEntity):
    """Qubo purifier with power, three fan speeds, and operating presets."""

    _attr_supported_features = (
        FanEntityFeature.SET_SPEED
        | FanEntityFeature.PRESET_MODE
        | FanEntityFeature.TURN_ON
        | FanEntityFeature.TURN_OFF
    )
    _attr_speed_count = len(SPEEDS)
    _attr_preset_modes = list(PRESET_MODES)

    def __init__(self, hub):
        self._hub = hub
        self._attr_name = hub.device_name
        self._attr_unique_id = f"{hub.device_uuid}_fan"

    @property
    def device_info(self):
        return DeviceInfo(
            identifiers={(DOMAIN, self._hub.device_uuid)},
            name=self._hub.device_name,
            manufacturer="Qubo",
            model="Smart Air Purifier",
        )

    @property
    def is_on(self):
        return self._hub.state

    @property
    def percentage(self):
        if not self._hub.state:
            return 0
        return round((int(self._hub.speed) / len(SPEEDS)) * 100)

    @property
    def preset_mode(self):
        return {"auto": "Auto", "manual": "Manual", "sleep": "Sleep", "qsensai": "QSensAI"}.get(
            self._hub.mode, "Auto"
        )

    @property
    def available(self):
        return self._hub.available

    async def async_turn_on(self, percentage=None, preset_mode=None, **kwargs):
        if not self._hub.state:
            await self._hub.purifier_turn_on()
            self._hub.state = True
        if percentage is not None and percentage > 0:
            await self.async_set_percentage(percentage)
        if preset_mode is not None:
            await self.async_set_preset_mode(preset_mode)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs):
        await self._hub.purifier_turn_off()
        self._hub.state = False
        self.async_write_ha_state()

    async def async_set_percentage(self, percentage):
        if percentage <= 0:
            await self.async_turn_off()
            return
        speed_index = min(3, max(1, round(percentage * 3 / 100)))
        await self._hub.purifier_set_speed(speed_index)
        self._hub.speed = str(speed_index)
        if not self._hub.state:
            self._hub.state = True
        self.async_write_ha_state()

    async def async_set_preset_mode(self, preset_mode):
        if preset_mode not in PRESET_MODES:
            return
        mode = preset_mode.lower()
        await self._hub.purifier_set_mode(mode)
        self._hub.mode = mode
        self.async_write_ha_state()

    async def async_added_to_hass(self):
        self._hub.register_callback(self.async_write_ha_state)

    async def async_will_remove_from_hass(self):
        self._hub.unregister_callback(self.async_write_ha_state)
