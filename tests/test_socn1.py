"""SOCN1 has its own property list and never inherits metering controls."""

from copy import deepcopy
import importlib.util
import unittest

from test_client import FakeDevice, make_client
from test_native import settings
from custom_components.yutai_wifi.client import Identity, InvalidSetting, Snapshot
from custom_components.yutai_wifi.models import JDLS1, SOCN1


class Socn1Device(FakeDevice):
    def __init__(self):
        super().__init__()
        self.model = SOCN1.model
        self.reply = [{"did": "relay", "siid": 2, "piid": 1, "code": 0, "value": False}]
        self.settings = {key: value for key, value in settings().items() if key != "power_limit"}

    def send(self, method, parameters, *, retry_count):
        if parameters[0]["did"] == "relay":
            return super().send(method, parameters, retry_count=retry_count)
        self.calls.append((method, deepcopy(parameters)))
        assert method == "get_properties"
        assert retry_count == 0
        return [{**prop, "code": 0, "value": self.settings[prop["did"]]} for prop in parameters]


class Socn1ClientTests(unittest.TestCase):
    def test_read_uses_only_socn1_properties_and_shared_settings(self):
        device = Socn1Device()
        client, _ = make_client(device, expected_model=SOCN1.model, include_settings=True)
        state = client.read()
        self.assertEqual(state.identity.model, SOCN1.model)
        self.assertEqual(set(state.values), {"relay"} | set(device.settings))
        self.assertEqual(device.calls[0], ("get_properties", [{"did": "relay", "siid": 2, "piid": 1}]))
        self.assertEqual(
            {(p["siid"], p["piid"]) for p in device.calls[1][1]},
            {(2, 2), (4, 1), (7, 1), (7, 2), (7, 4), (7, 6), (7, 7), (7, 8)},
        )
        self.assertTrue(all(method == "get_properties" for method, _ in device.calls))

    def test_unsupported_power_limit_rejected_before_any_write(self):
        device = Socn1Device()
        client, _ = make_client(device, expected_model=SOCN1.model, include_settings=True)
        with self.assertRaises(InvalidSetting):
            client.set_native("power_limit", {"value": 100})
        self.assertTrue(all(method == "get_properties" for method, _ in device.calls))

    def test_relay_write_still_targets_the_socn1_relay(self):
        device = Socn1Device()
        client, _ = make_client(device, expected_model=SOCN1.model)
        state = client.set_relay(True)
        self.assertTrue(state.values["relay"])
        writes = [params for method, params in device.calls if method == "set_properties"]
        self.assertEqual(writes, [[{"did": "relay", "siid": 2, "piid": 1, "value": True}]])


HAS_HA = importlib.util.find_spec("homeassistant") is not None
if HAS_HA:
    import test_ha as ha_tests
    from custom_components.yutai_wifi import number, select, sensor, switch


@unittest.skipUnless(HAS_HA, "Requires real Home Assistant runtime")
class Socn1PlatformTests(unittest.IsolatedAsyncioTestCase):
    if HAS_HA:
        asyncSetUp = ha_tests.HATests.asyncSetUp
        asyncTearDown = ha_tests.HATests.asyncTearDown
        mock = ha_tests.HATests.mock

    async def prepare(self, model):
        values = settings()
        values.update(relay=True, energy=0.25, power=5, current=0.04, voltage=230)
        if model == SOCN1.model:
            values = {key: values[key] for key in {"relay"} | {p.key for p in SOCN1.settings}}
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, "model": model})
        self.client.read.return_value = Snapshot(
            Identity(model, self.entry.unique_id, "test", "test"), values
        )
        await self.coordinator.async_refresh()
        self.entry.runtime_data = self.coordinator

    async def entities(self, platform):
        result = []
        await platform.async_setup_entry(self.hass, self.entry, lambda items: result.extend(items))
        return result

    async def test_socn1_has_no_meter_sensors_or_power_limit_control(self):
        await self.prepare(SOCN1.model)
        self.assertEqual(await self.entities(sensor), [])
        self.assertEqual(len(await self.entities(switch)), 9)
        self.assertEqual(len(await self.entities(select)), 1)
        self.assertEqual([item.setting_key for item in await self.entities(number)], ["double_click"])
        self.client.set_relay.assert_not_called()
        self.client.set_native.assert_not_called()

    async def test_jdls1_keeps_existing_entities(self):
        await self.prepare(JDLS1.model)
        self.assertEqual(len(await self.entities(sensor)), 4)
        self.assertEqual(len(await self.entities(switch)), 9)
        self.assertEqual(len(await self.entities(select)), 1)
        self.assertEqual(
            [item.setting_key for item in await self.entities(number)], ["power_limit", "double_click"]
        )


if __name__ == "__main__":
    unittest.main()
