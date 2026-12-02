"""Native entity and options-form tests in an isolated real HA runtime."""

import importlib.util
import unittest
from unittest.mock import AsyncMock

if importlib.util.find_spec("homeassistant") is None:
    raise unittest.SkipTest("Requires real Home Assistant runtime")

from homeassistant.exceptions import HomeAssistantError

import test_ha as ha_tests
from test_ha import snapshot
from test_native import settings
from custom_components.yutai_wifi.client import CommandFailed, InvalidSetting
from custom_components.yutai_wifi.native import decode
from custom_components.yutai_wifi.number import NativeNumber
from custom_components.yutai_wifi.options_flow import MENU, NativeOptionsFlow
from custom_components.yutai_wifi.select import PowerOnSelect
from custom_components.yutai_wifi.switch import NativeSwitch


class NativeHATests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = ha_tests.HATests.asyncSetUp
    asyncTearDown = ha_tests.HATests.asyncTearDown
    mock = ha_tests.HATests.mock

    async def prepare(self):
        data = snapshot()
        data.values.update(settings())
        self.client.read.return_value = data
        self.client.set_native.return_value = data
        await self.coordinator.async_refresh()
        self.entry.runtime_data = self.coordinator
        return data

    def flow(self):
        entry = self.entry

        class BoundOptionsFlow(NativeOptionsFlow):
            @property
            def config_entry(self):
                return entry

        result = BoundOptionsFlow()
        result.hass = self.hass
        result.handler = self.entry.entry_id
        return result

    async def test_all_native_entities_have_independent_ids_and_state(self):
        await self.prepare()
        entities = [
            NativeSwitch(self.coordinator, self.entry, key)
            for key in ("indicator", "child_lock", "dnd", "cycle", "jog")
        ]
        entities += [NativeSwitch(self.coordinator, self.entry, "timers", slot) for slot in (1, 2, 3)]
        entities += [
            NativeNumber(self.coordinator, self.entry, key) for key in ("power_limit", "double_click")
        ]
        entities += [PowerOnSelect(self.coordinator, self.entry, "power_on")]
        self.assertEqual(len({item.unique_id for item in entities}), 11)
        self.assertTrue(all(item.available for item in entities))
        self.assertTrue(entities[0].is_on)
        self.assertFalse(entities[5].is_on)
        self.assertEqual(entities[5].extra_state_attributes["on_time"], "00:00")
        self.assertEqual(entities[-1].current_option, "memory")
        self.client.set_native.assert_not_called()

    async def test_native_controls_call_correct_setting_and_slot(self):
        await self.prepare()
        await NativeSwitch(self.coordinator, self.entry, "timers", 2).async_turn_on()
        self.client.set_native.assert_called_with("timers", {"enabled": True}, 2, None)
        await NativeNumber(self.coordinator, self.entry, "power_limit").async_set_native_value(100.0)
        self.client.set_native.assert_called_with("power_limit", {"value": 100}, None, None)
        await PowerOnSelect(self.coordinator, self.entry, "power_on").async_select_option("off")
        self.client.set_native.assert_called_with("power_on", {"value": 1}, None, None)

    async def test_invalid_number_rejected_before_client(self):
        await self.prepare()
        entity = NativeNumber(self.coordinator, self.entry, "double_click")
        for value in (True, 1.5, float("nan"), float("inf")):
            with self.assertRaises(HomeAssistantError):
                await entity.async_set_native_value(value)
        self.client.set_native.assert_not_called()

    async def test_bad_optional_setting_only_unavailable_for_that_entity(self):
        data = await self.prepare()
        data.values["timers"] = None
        self.assertFalse(NativeSwitch(self.coordinator, self.entry, "timers", 1).available)
        self.assertTrue(NativeSwitch(self.coordinator, self.entry, "indicator").available)

    async def test_rejected_input_does_not_mark_connection_unavailable(self):
        await self.prepare()
        self.client.set_native.side_effect = InvalidSetting()
        with self.assertRaises(HomeAssistantError):
            await self.coordinator.async_set_native("jog", {"enabled": True})
        self.assertTrue(self.coordinator.last_update_success)

    async def test_failed_write_marks_unconfirmed(self):
        await self.prepare()
        self.client.set_native.side_effect = CommandFailed()
        with self.assertRaises(HomeAssistantError):
            await self.coordinator.async_set_native("indicator", {"value": False})
        self.assertFalse(self.coordinator.last_update_success)

    async def test_menu_and_all_forms_open_without_writing(self):
        await self.prepare()
        self.coordinator.async_request_refresh = AsyncMock()
        flow = self.flow()
        self.assertEqual((await flow.async_step_init())["menu_options"], [*MENU, "energy_subscription"])
        form = await flow.async_step_energy_subscription()
        self.assertEqual(form["step_id"], "energy_subscription")
        self.assertEqual(
            (await flow.async_step_energy_subscription({"enabled": True}))["data"],
            {"local_energy_subscription": True},
        )
        for step in MENU:
            result = await getattr(flow, "async_step_" + step)()
            self.assertEqual(result["type"], "form")
            self.assertEqual(result["step_id"], step)
            fields = {str(field) for field in result["data_schema"].schema}
            self.assertIn("confirm", fields)
        self.client.set_native.assert_not_called()

    async def test_confirmation_required_then_one_write(self):
        await self.prepare()
        self.coordinator.async_request_refresh = AsyncMock()
        flow = self.flow()
        await flow.async_step_dnd()
        data = {**decode("dnd", settings()["dnd"]), "confirm": False}
        result = await flow.async_step_dnd(data)
        self.assertEqual(result["errors"]["confirm"], "confirmation_required")
        self.client.set_native.assert_not_called()
        data.update(confirm=True, enabled=True)
        result = await flow.async_step_dnd(data)
        self.assertEqual(result["type"], "create_entry")
        self.client.set_native.assert_called_once_with(
            "dnd", {"enabled": True, "start": "22:00", "end": "06:00"}, None, settings()["dnd"]
        )

    async def test_uncertain_write_closes_form_without_retries(self):
        await self.prepare()
        self.coordinator.async_request_refresh = AsyncMock()
        flow = self.flow()
        await flow.async_step_jog()
        self.client.set_native.side_effect = CommandFailed()
        result = await flow.async_step_jog(
            {**decode("jog", settings()["jog"]), "enabled": True, "confirm": True}
        )
        self.assertEqual(result["type"], "abort")
        self.assertEqual(result["reason"], "write_unconfirmed")
        self.assertEqual(self.client.set_native.call_count, 1)

    async def test_offline_form_does_not_fabricate_defaults(self):
        await self.prepare()
        self.coordinator.async_request_refresh = AsyncMock()
        self.coordinator.last_update_success = False
        result = await self.flow().async_step_timer_1()
        self.assertEqual(result["reason"], "device_unavailable")
        self.client.set_native.assert_not_called()
