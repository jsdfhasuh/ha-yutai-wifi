"""Serialized executor I/O, bounded polling, and verified command state."""

import asyncio
from datetime import timedelta
import logging
from time import monotonic

from homeassistant.const import CONF_HOST
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .address_resolver import resolve_addresses
from .client import CannotConnect, CommandFailed, InvalidSetting, PlugClient, UnsupportedModel, WrongDevice
from .const import (
    ADDRESS_LOOKUP_SECONDS,
    CONF_AUTO_IP,
    CONF_MAC,
    CONF_MODEL,
    CONF_TOKEN,
    DOMAIN,
    POLL_SECONDS,
)

_LOGGER = logging.getLogger(__name__)


class PlugCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry, client):
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(seconds=POLL_SECONDS),
            always_update=False,
        )
        self.client = client
        self.energy = None
        self._entry = entry
        self._host = entry.data[CONF_HOST]
        self._io_lock = asyncio.Lock()

    async def _run(self, method, *args):
        future = self.hass.async_add_executor_job(method, *args)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            # A cancelled coroutine must not release the I/O lock before its thread ends.
            try:
                await future
            except Exception:
                pass
            raise

    async def _async_update_data(self):
        async with self._io_lock:
            try:
                return await self._run(self.client.read)
            except (CannotConnect, UnsupportedModel, WrongDevice):
                snapshot = await self._recover_address()
                if snapshot is not None:
                    return snapshot
                raise UpdateFailed("Local device identity or property read failed") from None

    async def _recover_address(self):
        data = dict(self._entry.data)
        if not data.get(CONF_AUTO_IP, True):
            return None
        cooldowns = self.hass.data.setdefault(DOMAIN, {}).setdefault("address_lookup_times", {})
        now = monotonic()
        previous = cooldowns.get(self._entry.entry_id)
        if previous is not None and now - previous < ADDRESS_LOOKUP_SECONDS:
            return None
        # Keep the cooldown across coordinator recreation after a failed first refresh.
        cooldowns[self._entry.entry_id] = now
        addresses = await self._run(resolve_addresses, data[CONF_MAC])
        for host in addresses[:3]:
            if host == self._host:
                continue
            candidate = PlugClient(
                host,
                data[CONF_TOKEN],
                expected_mac=data[CONF_MAC],
                expected_model=data[CONF_MODEL],
                include_settings=True,
            )
            try:
                snapshot = await self._run(candidate.read)
            except (CannotConnect, UnsupportedModel, WrongDevice):
                continue
            if dict(self._entry.data) != data:
                return None
            # Only an authenticated read may promote a discovered address. Writes are never replayed.
            self.hass.config_entries.async_update_entry(self._entry, data={**data, CONF_HOST: host})
            self.client = candidate
            self._host = host
            return snapshot
        return None

    async def async_set_relay(self, on):
        async with self._io_lock:
            try:
                snapshot = await self._run(self.client.set_relay, on)
            except (CannotConnect, CommandFailed, UnsupportedModel, WrongDevice):
                self.async_set_update_error(UpdateFailed("Relay result is unconfirmed"))
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="command_failed"
                ) from None
            self.async_set_updated_data(snapshot)

    async def async_set_native(self, key, patch, slot=None, expected=None):
        async with self._io_lock:
            try:
                snapshot = await self._run(self.client.set_native, key, patch, slot, expected)
            except InvalidSetting:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="invalid_setting"
                ) from None
            except (CannotConnect, CommandFailed, UnsupportedModel, WrongDevice):
                self.async_set_update_error(UpdateFailed("Native setting result is unconfirmed"))
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="setting_failed"
                ) from None
            self.async_set_updated_data(snapshot)
