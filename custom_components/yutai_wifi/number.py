"""Native limits and physical-button duration, never immediate countdown actions."""

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.exceptions import HomeAssistantError

from .entity import NativeEntity
from .const import CONF_MODEL
from .models import PROFILES

PARALLEL_UPDATES = 0


async def async_setup_entry(hass, entry, async_add_entities):
    settings = {prop.key for prop in PROFILES[entry.data[CONF_MODEL]].settings}
    async_add_entities(
        [
            NativeNumber(entry.runtime_data, entry, key)
            for key in ("power_limit", "double_click")
            if key in settings
        ]
    )


class NativeNumber(NativeEntity, NumberEntity):
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0

    def __init__(self, coordinator, entry, key):
        super().__init__(coordinator, entry, key)
        self._attr_native_max_value = 5000 if key == "power_limit" else 1439
        self._attr_native_step = 100 if key == "power_limit" else 1
        self._attr_native_unit_of_measurement = "W" if key == "power_limit" else "min"

    @property
    def native_value(self):
        return self.setting["value"] if self.setting else None

    async def async_set_native_value(self, value):
        if type(value) not in (float, int) or not float(value).is_integer():
            raise HomeAssistantError("Setting requires a whole number")
        await self.coordinator.async_set_native(self.setting_key, {"value": int(value)})
