"""Synthetic native-protocol fixtures; no real credentials, schedules or I/O."""

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import unittest

from test_client import FakeDevice, make_client
from custom_components.yutai_wifi import native
from custom_components.yutai_wifi.client import CommandFailed, InvalidSetting, WrongDevice
from custom_components.yutai_wifi.models import JDLS1


def settings():
    return {
        "power_on": 0,
        "indicator": True,
        "child_lock": False,
        "power_limit": 0,
        "double_click": 0,
        "jog": 65536 + 90,
        "dnd": "aa06001600060022",
        "cycle": "aa0c040000173b001e001e009e",
        "timers": "aa13020000173b00020000173b00020000173b000f",
    }


class NativeDevice(FakeDevice):
    def __init__(self):
        super().__init__()
        self.settings = settings()
        self.reject_settings = False
        self.bad_ack = False

    def send(self, method, parameters, *, retry_count):
        assert retry_count == 0
        if parameters[0]["did"] == "relay":
            return super().send(method, parameters, retry_count=retry_count)
        self.calls.append((method, deepcopy(parameters)))
        if method == "get_properties":
            if self.reject_settings:
                raise TimeoutError("synthetic optional settings failure")
            return [{**prop, "code": 0, "value": self.settings[prop["did"]]} for prop in parameters]
        if method == "set_properties":
            if self.apply_write:
                self.settings[parameters[0]["did"]] = parameters[0]["value"]
            if isinstance(self.ack, Exception):
                raise self.ack
            return [
                {
                    **{k: v for k, v in parameters[0].items() if k != "value"},
                    "code": -1 if self.bad_ack else 0,
                }
            ]
        raise AssertionError("Unexpected method")


class CodecTests(unittest.TestCase):
    def test_all_golden_fixtures_decode_and_reencode_unchanged(self):
        for key, raw in settings().items():
            value = native.decode(key, raw)
            with self.subTest(key=key):
                if key == "timers":
                    for slot in range(1, 4):
                        self.assertEqual(native.update(key, raw, value[slot - 1], slot), raw)
                else:
                    self.assertEqual(native.update(key, raw, value), raw)

    def test_local_timer_preserves_other_slots_and_checksum_width(self):
        raw = settings()["timers"]
        result = native.update("timers", raw, {"enabled": True, "weekdays": list(native.WEEKDAYS)}, 2)
        old, new = bytes.fromhex(raw), bytes.fromhex(result)
        self.assertEqual(old[2:8], new[2:8])
        self.assertEqual(old[14:20], new[14:20])
        self.assertEqual(new[8], 3)
        self.assertEqual(new[13], 254)
        self.assertEqual(len(new), 21)
        self.assertEqual(new[-1], sum(new[1:-1]) & 255)

    def test_invalid_frames_reserved_bits_and_types_rejected(self):
        cases = [
            ("dnd", "aa06001600060023"),
            ("dnd", "aa0600160006002"),
            ("dnd", native.frame(6, [2, 22, 0, 6, 0])),
            ("cycle", native.frame(12, [20, 0, 0, 23, 59, 0, 30, 0, 30, 0])),
            ("timers", native.frame(19, [10, 0, 0, 23, 59, 0] * 3)),
            ("timers", native.frame(19, [2, 0, 0, 23, 59, 1] * 3)),
            ("jog", 2 << 24),
            ("jog", 2 << 16),
            ("child_lock", 1),
            ("power_on", True),
            ("power_limit", 50),
            ("power_limit", 5100),
            ("double_click", 1440),
        ]
        for key, value in cases:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                native.decode(key, value)

    def test_input_limits(self):
        for key, patch, slot in [
            ("dnd", {"start": "24:00"}, None),
            ("dnd", {"start": "10:00:01"}, None),
            ("cycle", {"on_minutes": 1440}, None),
            ("jog", {"seconds": 3600}, None),
            ("timers", {"enabled": True}, 0),
            ("indicator", {"value": 1}, None),
            ("jog", {"enabled": 1}, None),
            ("dnd", {"unknown": 0}, None),
        ]:
            with self.subTest(key=key, patch=patch), self.assertRaises(ValueError):
                native.validate_patch(key, patch, slot)

    def test_empty_weekdays_is_once_and_daily_roundtrips(self):
        self.assertEqual(native.days_mask([]), 0)
        self.assertEqual(native.days_list(254), list(native.WEEKDAYS))
        with self.assertRaises(ValueError):
            native.days_mask(["monday", "monday"])

    def test_invalid_enabled_task_rejected_but_disabling_allowed(self):
        raw = native.frame(6, [0, 0, 0, 0, 0])
        self.assertEqual(native.update("dnd", raw, {"enabled": False}), raw)
        with self.assertRaises(ValueError):
            native.update("dnd", raw, {"enabled": True})
        with self.assertRaises(ValueError):
            native.update("jog", 0, {"enabled": True})
        with self.assertRaises(ValueError):
            native.update("timers", settings()["timers"], {"enabled": True, "on_action": False}, 1)


class NativeClientTests(unittest.TestCase):
    def make(self):
        device = NativeDevice()
        client, _ = make_client(
            device, include_settings=True, expected_mac=device.mac, expected_model=JDLS1.model
        )
        return client, device

    def test_read_only_loads_all_settings(self):
        client, device = self.make()
        snapshot = client.read()
        self.assertTrue(all(snapshot.values[key] == value for key, value in settings().items()))
        self.assertTrue(all(method == "get_properties" for method, _ in device.calls))

    def test_optional_timeout_does_not_hide_metering(self):
        client, device = self.make()
        device.reject_settings = True
        state = client.read()
        self.assertEqual(state.values["voltage"], 230)
        self.assertTrue(all(state.values[key] is None for key in settings()))

    def test_invalid_native_property_is_unavailable_individually(self):
        client, device = self.make()
        device.settings["power_limit"] = 13
        state = client.read()
        self.assertIsNone(state.values["power_limit"])
        self.assertTrue(state.values["indicator"])

    def test_all_nine_properties_have_one_verified_write(self):
        updates = {
            "power_on": {"value": 1},
            "indicator": {"value": False},
            "child_lock": {"value": True},
            "power_limit": {"value": 100},
            "double_click": {"value": 1},
            "dnd": {"enabled": True},
            "cycle": {"enabled": True},
            "jog": {"enabled": True},
            "timers": {"enabled": True},
        }
        for key, patch in updates.items():
            with self.subTest(key=key):
                client, device = self.make()
                result = client.set_native(key, patch, 1 if key == "timers" else None)
                self.assertEqual(result.values[key], device.settings[key])
                writes = [params for method, params in device.calls if method == "set_properties"]
                self.assertEqual(len(writes), 1)
                self.assertEqual(writes[0][0]["did"], key)

    def test_noop_and_stale_form_never_write(self):
        client, device = self.make()
        client.set_native("indicator", {"value": True})
        with self.assertRaises(InvalidSetting):
            client.set_native("indicator", {"value": False}, expected=False)
        self.assertFalse(any(method == "set_properties" for method, _ in device.calls))

    def test_conflicts_and_unknown_dependencies_never_write(self):
        for missing in (False, True):
            client, device = self.make()
            device.settings["jog"] = None if missing else (1 << 24) | 90
            with self.assertRaises(InvalidSetting):
                client.set_native("cycle", {"enabled": True})
            self.assertFalse(any(method == "set_properties" for method, _ in device.calls))
        client, device = self.make()
        device.settings["double_click"] = 1
        with self.assertRaises(InvalidSetting):
            client.set_native("jog", {"enabled": True})
        self.assertFalse(any(method == "set_properties" for method, _ in device.calls))

    def test_failed_ack_readback_and_timeout_are_not_retried(self):
        for mode in ("bad_ack", "no_apply", "timeout"):
            client, device = self.make()
            if mode == "bad_ack":
                device.bad_ack = True
            elif mode == "no_apply":
                device.apply_write = False
            else:
                device.ack = TimeoutError("synthetic")
            with self.subTest(mode=mode), self.assertRaises(CommandFailed):
                client.set_native("child_lock", {"value": True})
            self.assertEqual(sum(method == "set_properties" for method, _ in device.calls), 1)

    def test_wrong_identity_and_bad_input_never_write(self):
        client, device = self.make()
        with self.assertRaises(InvalidSetting):
            client.set_native("power_limit", {"value": 77})
        self.assertEqual(device.calls, [])
        device.mac = "02:00:00:00:00:02"
        with self.assertRaises(WrongDevice):
            client.set_native("child_lock", {"value": True})
        self.assertEqual(device.calls, [])

    def test_disabling_one_timer_is_allowed_during_external_mode_conflict(self):
        client, device = self.make()
        raw = native.update("timers", settings()["timers"], {"enabled": True}, 1)
        device.settings["timers"] = native.update("timers", raw, {"enabled": True}, 2)
        device.settings["jog"] = (1 << 24) | 90
        state = client.set_native("timers", {"enabled": False}, 1)
        slots = native.decode("timers", state.values["timers"])
        self.assertFalse(slots[0]["enabled"])
        self.assertTrue(slots[1]["enabled"])

    def test_concurrent_slot_updates_keep_both_changes(self):
        client, device = self.make()
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(client.set_native, "timers", {"enabled": True}, slot) for slot in (1, 2)
            ]
            for future in futures:
                future.result(timeout=5)
        slots = native.decode("timers", device.settings["timers"])
        self.assertTrue(slots[0]["enabled"])
        self.assertTrue(slots[1]["enabled"])
