"""Power-on behavior is distinct from the jog default state."""

from homeassistant.components.select import SelectEntity
from homeassistant.exceptions import HomeAssistantError

from .entity import NativeEntity
from .const import CONF_MODEL
from .models import PROFILES

PARALLEL_UPDATES = 0
OPTIONS = ("memory", "off", "on")


async def async_setup_entry(hass, entry, async_add_entities):
    settings = {prop.key for prop in PROFILES[entry.data[CONF_MODEL]].settings}
    async_add_entities(
        [PowerOnSelect(entry.runtime_data, entry, "power_on")] if "power_on" in settings else []
    )


class PowerOnSelect(NativeEntity, SelectEntity):
    _attr_options = list(OPTIONS)

    @property
    def current_option(self):
        return OPTIONS[self.setting["value"]] if self.setting else None

    async def async_select_option(self, option):
        if option not in OPTIONS:
            raise HomeAssistantError("Invalid power-on option")
        await self.coordinator.async_set_native("power_on", {"value": OPTIONS.index(option)})
