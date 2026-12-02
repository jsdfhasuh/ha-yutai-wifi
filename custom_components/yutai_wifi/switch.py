"""Explicit ON/OFF only; no toggle actions or automatic power restoration."""

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity

from .entity import NativeEntity, PlugEntity
from .const import CONF_MODEL
from .models import PROFILES

PARALLEL_UPDATES = 0


async def async_setup_entry(hass, entry, async_add_entities):
    settings = {prop.key for prop in PROFILES[entry.data[CONF_MODEL]].settings}
    async_add_entities(
        [PlugSwitch(entry.runtime_data, entry)]
        + [
            NativeSwitch(entry.runtime_data, entry, key, slot)
            for key, slot in (
                ("indicator", None),
                ("child_lock", None),
                ("dnd", None),
                ("cycle", None),
                ("jog", None),
                ("timers", 1),
                ("timers", 2),
                ("timers", 3),
            )
            if key in settings
        ]
    )


class PlugSwitch(PlugEntity, SwitchEntity):
    _attr_translation_key = "relay"
    _attr_device_class = SwitchDeviceClass.OUTLET

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "relay")

    @property
    def is_on(self):
        return self.coordinator.data.values.get("relay")

    async def async_turn_on(self, **kwargs):
        await self.coordinator.async_set_relay(True)

    async def async_turn_off(self, **kwargs):
        await self.coordinator.async_set_relay(False)


class NativeSwitch(NativeEntity, SwitchEntity):
    @property
    def is_on(self):
        value = self.setting
        return value.get("value", value.get("enabled")) if value else None

    async def _set(self, on):
        field = "value" if self.setting_key in {"indicator", "child_lock"} else "enabled"
        await self.coordinator.async_set_native(self.setting_key, {field: on}, self.slot)

    async def async_turn_on(self, **kwargs):
        await self._set(True)

    async def async_turn_off(self, **kwargs):
        await self._set(False)
