"""MAC address configuration with real HA flows and synthetic transport only."""

import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

if importlib.util.find_spec("homeassistant") is None:
    raise unittest.SkipTest("Requires real Home Assistant 2026.10.4 runtime")

from homeassistant import config_entries
from homeassistant.core import HomeAssistant

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from custom_components.yutai_wifi.client import CannotConnect, PlugClient, WrongDevice
from custom_components.yutai_wifi.config_flow import YutaiWifiConfigFlow
from custom_components.yutai_wifi.const import DOMAIN
from test_ha import HOST, MAC, MODEL, TOKEN, make_entry, snapshot

NEW_HOST = "198.51.100.11"
OTHER_MAC = "020000000002"


class AddressFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="yutai-address-flow-")
        self.addCleanup(self.temp.cleanup)
        self.hass = HomeAssistant(self.temp.name)
        self.hass.config_entries = config_entries.ConfigEntries(self.hass, {})
        self.entry = make_entry()
        self.hass.config_entries._entries[self.entry.entry_id] = self.entry
        self.patches = []
        self.mock("homeassistant.config_entries.ConfigEntries._async_schedule_save")
        self.transport = self.mock(
            "custom_components.yutai_wifi.client.PlugClient._get_device",
            side_effect=AssertionError("Real device I/O is forbidden in flow tests"),
        )
        self.resolve = self.mock(
            "custom_components.yutai_wifi.config_flow.resolve_addresses", return_value=()
        )

    def mock(self, target, **kwargs):
        item = patch(target, **kwargs)
        self.patches.append(item)
        return item.start()

    async def asyncTearDown(self):
        await self.hass.async_block_till_done()
        await self.hass.async_stop(force=True)
        for item in reversed(self.patches):
            item.stop()

    def flow(self, reconfigure=False):
        flow = YutaiWifiConfigFlow()
        flow.hass = self.hass
        flow.handler = DOMAIN
        flow.context = {"source": "reconfigure" if reconfigure else "user"}
        if reconfigure:
            flow.context["entry_id"] = self.entry.entry_id
        return flow

    async def test_new_mac_and_token_allow_blank_ip(self):
        self.resolve.return_value = (NEW_HOST,)
        captured = []

        def read(client):
            captured.append(client)
            return snapshot(OTHER_MAC)

        with patch.object(PlugClient, "read", read):
            result = await self.flow().async_step_user(
                {"auto_ip": True, "mac": "02:00:00:00:00:02", "host": "", "token": TOKEN}
            )
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["data"]["host"], NEW_HOST)
        self.assertTrue(result["data"]["auto_ip"])
        self.assertEqual(result["data"]["mac"], OTHER_MAC)
        self.assertEqual(captured[0]._expected_mac, OTHER_MAC)
        self.assertEqual(captured[0]._token, TOKEN)
        self.resolve.assert_called_once_with(OTHER_MAC)
        self.transport.assert_not_called()

    async def test_missing_or_invalid_mac_never_starts_lookup(self):
        for value in ("", "not-a-mac", None):
            result = await self.flow().async_step_user({"auto_ip": True, "mac": value, "token": TOKEN})
            self.assertEqual(result["errors"], {"mac": "invalid_mac"})
        self.resolve.assert_not_called()
        self.transport.assert_not_called()

    async def test_invalid_fields_do_not_start_lookup(self):
        result = await self.flow().async_step_user(
            {"auto_ip": True, "mac": OTHER_MAC, "host": "localhost", "token": "invalid"}
        )
        self.assertEqual(result["errors"], {"host": "invalid_host", "token": "invalid_token"})
        self.resolve.assert_not_called()
        self.transport.assert_not_called()

    async def test_no_neighbor_and_no_fallback_gives_actionable_error(self):
        result = await self.flow().async_step_user({"auto_ip": True, "mac": OTHER_MAC, "token": TOKEN})
        self.assertEqual(result["errors"], {"base": "address_not_found"})
        self.transport.assert_not_called()

    async def test_legacy_manual_submission_needs_no_mac_or_lookup(self):
        with patch.object(PlugClient, "read", return_value=snapshot(OTHER_MAC)):
            result = await self.flow().async_step_user({"host": HOST, "token": TOKEN})
        self.assertEqual(result["type"], "create_entry")
        self.assertFalse(result["data"]["auto_ip"])
        self.assertEqual(result["data"]["host"], HOST)
        self.resolve.assert_not_called()

    async def test_manual_mode_requires_ip(self):
        result = await self.flow().async_step_user({"auto_ip": False, "host": "", "token": TOKEN})
        self.assertEqual(result["errors"], {"host": "invalid_host"})
        self.resolve.assert_not_called()
        self.transport.assert_not_called()

    async def test_failed_discovered_address_uses_manual_fallback(self):
        self.resolve.return_value = (NEW_HOST, NEW_HOST)
        addresses = []

        def read(client):
            addresses.append(client._host)
            self.assertEqual(client._expected_mac, OTHER_MAC)
            if client._host == NEW_HOST:
                raise CannotConnect()
            return snapshot(OTHER_MAC)

        with patch.object(PlugClient, "read", read):
            result = await self.flow().async_step_user(
                {"auto_ip": True, "mac": OTHER_MAC, "host": HOST, "token": TOKEN}
            )
        self.assertEqual(addresses, [NEW_HOST, HOST])
        self.assertEqual(result["data"]["host"], HOST)
        self.assertTrue(result["data"]["auto_ip"])

    async def test_reconfigure_keeps_saved_identity_and_blank_token(self):
        self.resolve.return_value = (NEW_HOST,)
        flow = self.flow(True)
        captured = []

        def read(client):
            captured.append(client)
            return snapshot()

        with (
            patch.object(PlugClient, "read", read),
            patch.object(
                flow,
                "async_update_reload_and_abort",
                return_value={"type": "abort", "reason": "reconfigure_successful"},
            ) as update,
        ):
            result = await flow.async_step_reconfigure(
                {"auto_ip": True, "host": "", "token": "", "mac": OTHER_MAC}
            )
        self.assertEqual(result["reason"], "reconfigure_successful")
        self.assertEqual(captured[0]._expected_mac, MAC)
        self.assertEqual(captured[0]._expected_model, MODEL)
        self.assertEqual(captured[0]._token, TOKEN)
        self.resolve.assert_called_once_with(MAC)
        data = update.call_args.kwargs["data_updates"]
        self.assertEqual(data["host"], NEW_HOST)
        self.assertEqual(data["mac"], MAC)
        self.assertTrue(data["auto_ip"])

    async def test_authentication_failure_keeps_existing_entry_unchanged(self):
        self.resolve.return_value = (NEW_HOST,)
        flow = self.flow(True)
        before = dict(self.entry.data)
        with (
            patch.object(PlugClient, "read", side_effect=CannotConnect()),
            patch.object(flow, "async_update_reload_and_abort") as update,
        ):
            result = await flow.async_step_reconfigure({"auto_ip": True, "host": HOST, "token": "22" * 16})
        self.assertEqual(result["errors"], {"base": "cannot_connect"})
        self.assertEqual(dict(self.entry.data), before)
        update.assert_not_called()

    async def test_wrong_identity_is_not_saved(self):
        self.resolve.return_value = (NEW_HOST,)
        flow = self.flow(True)
        with (
            patch.object(PlugClient, "read", side_effect=WrongDevice()),
            patch.object(flow, "async_update_reload_and_abort") as update,
        ):
            result = await flow.async_step_reconfigure({"auto_ip": True, "host": "", "token": ""})
        self.assertEqual(result["errors"], {"base": "wrong_device"})
        update.assert_not_called()

    async def test_reconfigure_form_does_not_expose_mac_or_prefill_token(self):
        result = await self.flow(True).async_step_reconfigure()
        fields = {str(field): field for field in result["data_schema"].schema}
        self.assertNotIn("mac", fields)
        self.assertIn("auto_ip", fields)
        token_default = fields["token"].default
        if callable(token_default):
            token_default = token_default()
        self.assertNotEqual(token_default, TOKEN)

    async def test_failed_manual_form_keeps_automatic_lookup_disabled(self):
        result = await self.flow().async_step_user({"auto_ip": False, "token": TOKEN})
        auto_field = next(field for field in result["data_schema"].schema if str(field) == "auto_ip")
        self.assertFalse(auto_field.default())


if __name__ == "__main__":
    unittest.main()
