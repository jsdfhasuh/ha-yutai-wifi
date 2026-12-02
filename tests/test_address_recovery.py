"""Real HA address recovery tests with synthetic clients and neighbor results."""

import asyncio
from threading import Event
import unittest
from unittest.mock import Mock, call

import test_ha as ha_tests

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.yutai_wifi.client import (
    CannotConnect,
    CommandFailed,
    PlugClient,
    UnsupportedModel,
    WrongDevice,
)
from custom_components.yutai_wifi.const import ADDRESS_LOOKUP_SECONDS, CONF_AUTO_IP, DOMAIN
from custom_components.yutai_wifi.coordinator import PlugCoordinator

NEW_HOST = "198.51.100.20"


class AddressRecoveryTests(unittest.IsolatedAsyncioTestCase):
    mock = ha_tests.HATests.mock
    asyncTearDown = ha_tests.HATests.asyncTearDown

    async def asyncSetUp(self):
        await ha_tests.HATests.asyncSetUp(self)
        self.set_auto_ip(True)
        self.client.read.side_effect = CannotConnect()
        self.candidate = Mock(spec=PlugClient)
        self.candidate.read.return_value = ha_tests.snapshot()
        self.candidate.set_relay.side_effect = lambda on: ha_tests.snapshot(on=on)
        self.candidate.set_native.return_value = ha_tests.snapshot()
        self.lookup = self.mock(
            "custom_components.yutai_wifi.coordinator.resolve_addresses", return_value=(NEW_HOST,)
        )
        self.factory = self.mock(
            "custom_components.yutai_wifi.coordinator.PlugClient", return_value=self.candidate
        )
        self.clock = self.mock("custom_components.yutai_wifi.coordinator.monotonic", return_value=100.0)

    def set_auto_ip(self, enabled):
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, CONF_AUTO_IP: enabled}
        )

    async def assert_update_failed(self, coordinator=None):
        with self.assertRaises(UpdateFailed) as caught:
            await (coordinator or self.coordinator)._async_update_data()
        self.assertNotIn(ha_tests.TOKEN, str(caught.exception))

    async def test_absent_auto_ip_defaults_to_enabled(self):
        data = dict(self.entry.data)
        data.pop(CONF_AUTO_IP)
        self.hass.config_entries.async_update_entry(self.entry, data=data)
        result = await self.coordinator._async_update_data()
        self.assertEqual(result, ha_tests.snapshot())
        self.lookup.assert_called_once_with(ha_tests.MAC)
        self.assertEqual(self.entry.data["host"], NEW_HOST)

    async def test_explicit_false_disables_lookup(self):
        self.set_auto_ip(False)
        await self.assert_update_failed()
        self.lookup.assert_not_called()
        self.factory.assert_not_called()
        self.assertIs(self.coordinator.client, self.client)
        self.assertEqual(self.entry.data["host"], ha_tests.HOST)

    async def test_verified_recovery_preserves_entry_identity_and_other_fields(self):
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, "synthetic_extra": "retain"}
        )
        before = dict(self.entry.data)
        identity = (self.entry.entry_id, self.entry.unique_id, self.entry.title)
        result = await self.coordinator._async_update_data()
        self.assertEqual(result, ha_tests.snapshot())
        self.assertEqual(dict(self.entry.data), {**before, "host": NEW_HOST})
        self.assertEqual((self.entry.entry_id, self.entry.unique_id, self.entry.title), identity)
        self.assertIs(self.coordinator.client, self.candidate)
        self.factory.assert_called_once_with(
            NEW_HOST,
            ha_tests.TOKEN,
            expected_mac=ha_tests.MAC,
            expected_model=ha_tests.MODEL,
            include_settings=True,
        )
        self.client.set_relay.assert_not_called()
        self.candidate.set_relay.assert_not_called()
        self.candidate.set_native.assert_not_called()

    async def test_wrong_device_at_old_address_can_recover_read_only(self):
        self.client.read.side_effect = WrongDevice()
        await self.coordinator._async_update_data()
        self.assertIs(self.coordinator.client, self.candidate)
        self.lookup.assert_called_once_with(ha_tests.MAC)
        self.client.set_relay.assert_not_called()

    async def test_candidate_errors_never_promote_client_or_address(self):
        before = dict(self.entry.data)
        for error in (CannotConnect(), WrongDevice(), UnsupportedModel()):
            with self.subTest(error=type(error).__name__):
                self.hass.data.setdefault(DOMAIN, {}).pop("address_lookup_times", None)
                self.candidate.read.side_effect = error
                await self.assert_update_failed()
                self.assertEqual(dict(self.entry.data), before)
                self.assertIs(self.coordinator.client, self.client)
        self.client.set_relay.assert_not_called()
        self.candidate.set_relay.assert_not_called()
        self.candidate.set_native.assert_not_called()

    async def test_old_address_is_excluded_from_candidates(self):
        self.lookup.return_value = (ha_tests.HOST, NEW_HOST)
        await self.coordinator._async_update_data()
        self.assertEqual(self.factory.call_count, 1)
        self.assertEqual(self.factory.call_args.args[0], NEW_HOST)

    async def test_only_old_address_does_not_retry_same_client(self):
        self.lookup.return_value = (ha_tests.HOST,)
        await self.assert_update_failed()
        self.client.read.assert_called_once_with()
        self.factory.assert_not_called()

    async def test_cooldown_survives_coordinator_recreation(self):
        self.candidate.read.side_effect = CannotConnect()
        await self.assert_update_failed()
        replacement = PlugCoordinator(self.hass, self.entry, self.client)
        self.clock.return_value = 100.0 + ADDRESS_LOOKUP_SECONDS - 1
        await self.assert_update_failed(replacement)
        self.lookup.assert_called_once_with(ha_tests.MAC)
        self.candidate.read.assert_called_once_with()

    async def test_expired_cooldown_allows_new_lookup(self):
        self.candidate.read.side_effect = CannotConnect()
        await self.assert_update_failed()
        self.clock.return_value = 100.0 + ADDRESS_LOOKUP_SECONDS
        await self.assert_update_failed()
        self.assertEqual(self.lookup.call_count, 2)
        self.assertEqual(self.candidate.read.call_count, 2)

    async def test_cooldown_is_per_config_entry(self):
        self.candidate.read.side_effect = CannotConnect()
        await self.assert_update_failed()
        other_entry = ha_tests.make_entry("020000000002")
        self.hass.config_entries._entries[other_entry.entry_id] = other_entry
        self.hass.config_entries.async_update_entry(
            other_entry, data={**other_entry.data, CONF_AUTO_IP: True}
        )
        other_client = Mock()
        other_client.read.side_effect = CannotConnect()
        other = PlugCoordinator(self.hass, other_entry, other_client)
        await self.assert_update_failed(other)
        self.assertEqual(self.lookup.call_args_list, [call(ha_tests.MAC), call(other_entry.unique_id)])
        self.assertEqual(self.factory.call_count, 2)

    async def test_concurrent_reconfigure_aborts_candidate_promotion(self):
        entered, release = Event(), Event()

        def slow_read():
            entered.set()
            if not release.wait(3):
                raise RuntimeError("Synthetic read deadline")
            return ha_tests.snapshot()

        self.candidate.read.side_effect = slow_read
        read_task = asyncio.create_task(self.coordinator._async_update_data())
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            replacement_data = {**self.entry.data, "token": "22" * 16}
            self.hass.config_entries.async_update_entry(self.entry, data=replacement_data)
        finally:
            release.set()
        with self.assertRaises(UpdateFailed):
            await read_task
        self.assertEqual(dict(self.entry.data), replacement_data)
        self.assertIs(self.coordinator.client, self.client)
        self.candidate.set_relay.assert_not_called()

    async def test_failed_writes_do_not_lookup_or_replay(self):
        self.client.set_relay.side_effect = CommandFailed()
        with self.assertRaises(HomeAssistantError):
            await self.coordinator.async_set_relay(True)
        self.client.set_native.side_effect = CommandFailed()
        patch = {"enabled": False}
        with self.assertRaises(HomeAssistantError):
            await self.coordinator.async_set_native("jog", patch)
        self.client.set_relay.assert_called_once_with(True)
        self.client.set_native.assert_called_once_with("jog", patch, None, None)
        self.lookup.assert_not_called()
        self.factory.assert_not_called()

    async def test_recovered_client_receives_each_later_write_once(self):
        await self.coordinator._async_update_data()
        await self.coordinator.async_set_relay(True)
        patch = {"enabled": False}
        await self.coordinator.async_set_native("jog", patch)
        self.candidate.set_relay.assert_called_once_with(True)
        self.candidate.set_native.assert_called_once_with("jog", patch, None, None)
        self.client.set_relay.assert_not_called()
        self.client.set_native.assert_not_called()
        self.lookup.assert_called_once_with(ha_tests.MAC)

    async def test_cancelled_lookup_holds_io_lock_until_executor_finishes(self):
        entered, release = Event(), Event()

        def slow_lookup(_mac):
            entered.set()
            if not release.wait(3):
                raise RuntimeError("Synthetic lookup deadline")
            return (NEW_HOST,)

        self.lookup.side_effect = slow_lookup
        read_task = asyncio.create_task(self.coordinator._async_update_data())
        command = None
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            read_task.cancel()
            command = asyncio.create_task(self.coordinator.async_set_relay(True))
            await asyncio.sleep(0.03)
            self.client.set_relay.assert_not_called()
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await read_task
        if command is not None:
            await command
        self.client.set_relay.assert_called_once_with(True)
        self.factory.assert_not_called()

    async def test_cancelled_candidate_read_does_not_promote_or_release_lock_early(self):
        entered, release = Event(), Event()

        def slow_read():
            entered.set()
            if not release.wait(3):
                raise RuntimeError("Synthetic read deadline")
            return ha_tests.snapshot()

        self.candidate.read.side_effect = slow_read
        read_task = asyncio.create_task(self.coordinator._async_update_data())
        command = None
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            read_task.cancel()
            command = asyncio.create_task(self.coordinator.async_set_relay(True))
            await asyncio.sleep(0.03)
            self.client.set_relay.assert_not_called()
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await read_task
        if command is not None:
            await command
        self.assertIs(self.coordinator.client, self.client)
        self.assertEqual(self.entry.data["host"], ha_tests.HOST)
        self.client.set_relay.assert_called_once_with(True)
        self.candidate.set_relay.assert_not_called()


if __name__ == "__main__":
    unittest.main()
