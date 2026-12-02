"""Yutai Wi-Fi local integration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .const import CONF_MAC, CONF_MODEL, CONF_TOKEN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    from homeassistant.const import CONF_HOST, Platform

    from .client import PlugClient
    from .coordinator import PlugCoordinator

    client = PlugClient(
        entry.data[CONF_HOST],
        entry.data[CONF_TOKEN],
        expected_mac=entry.data[CONF_MAC],
        expected_model=entry.data[CONF_MODEL],
        include_settings=True,
    )
    coordinator = PlugCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    from .models import JDLS1

    if entry.data[CONF_MODEL] == JDLS1.model:
        from homeassistant.const import EVENT_HOMEASSISTANT_STOP
        from .energy import OPTION, EnergyCoordinator

        meter = coordinator.energy = EnergyCoordinator(hass, entry)

        async def changed(_hass, updated):
            if not hass.is_stopping:
                await meter.configure(bool(updated.options.get(OPTION)), explicit=True)

        async def stopping(_event):
            await meter.configure(False)

        entry.async_on_unload(entry.add_update_listener(changed))
        entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stopping))
        await meter.configure(bool(entry.options.get(OPTION)))
    await hass.config_entries.async_forward_entry_setups(
        entry, [Platform.SENSOR, Platform.SWITCH, Platform.SELECT, Platform.NUMBER]
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    from homeassistant.const import Platform

    unloaded = await hass.config_entries.async_unload_platforms(
        entry, [Platform.SENSOR, Platform.SWITCH, Platform.SELECT, Platform.NUMBER]
    )
    if unloaded and (meter := getattr(entry.runtime_data, "energy", None)) is not None:
        await meter.configure(False)
    return unloaded
