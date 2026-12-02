"""Synthetic neighbor tables only; no real host or network access."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from custom_components.yutai_wifi.address_resolver import (
    MAX_BYTES,
    MAX_LINES,
    parse_arp_table,
    resolve_addresses,
)

MAC = "02:00:00:00:00:01"
OTHER_MAC = "02:00:00:00:00:02"
HEADER = "IP address       HW type     Flags       HW address            Mask     Device\n"


def row(ip="198.51.100.10", mac=MAC, hw="0x1", flags="0x2"):
    return f"{ip} {hw} {flags} {mac} * br-lan\n"


class AddressResolverTests(unittest.TestCase):
    def test_exact_mac_match_and_normalization(self):
        table = HEADER + row(mac=OTHER_MAC) + row("198.51.100.20")
        for mac in (MAC, MAC.upper(), MAC.replace(":", "-"), MAC.replace(":", "")):
            with self.subTest(mac=mac):
                self.assertEqual(parse_arp_table(table, mac), ("198.51.100.20",))

    def test_unique_deterministic_candidates(self):
        table = HEADER + row("198.51.100.20") + row() + row("198.51.100.20")
        self.assertEqual(parse_arp_table(table, MAC), ("198.51.100.10", "198.51.100.20"))

    def test_ambiguous_candidate_limit_is_fail_closed(self):
        table = HEADER + "".join(row(f"198.51.100.{number}") for number in range(10, 14))
        self.assertEqual(parse_arp_table(table, MAC), ())

    def test_maximum_three_candidates_are_allowed(self):
        table = HEADER + "".join(row(f"198.51.100.{number}") for number in range(10, 13))
        self.assertEqual(len(parse_arp_table(table, MAC)), 3)

    def test_only_completed_ethernet_rows_are_allowed(self):
        for hw, flags in (
            ("0x1", "0x0"),
            ("0x1", "0x4"),
            ("0x2", "0x2"),
            ("bad", "0x2"),
            ("0x1", "bad"),
            ("0x1", "-1"),
            ("0x1", "0x10002"),
        ):
            with self.subTest(hw=hw, flags=flags):
                self.assertEqual(parse_arp_table(HEADER + row(hw=hw, flags=flags), MAC), ())
        self.assertEqual(parse_arp_table(HEADER + row(flags="0x6"), MAC), ("198.51.100.10",))

    def test_invalid_or_non_unicast_addresses_are_ignored(self):
        for ip in (
            "not-an-ip",
            "::1",
            "127.0.0.1",
            "0.0.0.0",
            "224.0.0.1",
            "255.255.255.255",
            "240.1.2.3",
            "198.051.100.10",
            "198.51.100.999",
        ):
            with self.subTest(ip=ip):
                self.assertEqual(parse_arp_table(HEADER + row(ip), MAC), ())

    def test_malformed_rows_are_ignored_without_hiding_valid_rows(self):
        table = HEADER + "garbage\n" + row().rstrip() + " extra\n" + "198.51.100.30\n" + row()
        self.assertEqual(parse_arp_table(table, MAC), ("198.51.100.10",))

    def test_missing_target_or_invalid_mac_yields_no_addresses(self):
        self.assertEqual(parse_arp_table(HEADER + row(mac=OTHER_MAC), MAC), ())
        for mac in (
            None,
            123,
            "",
            "garbage",
            "00:00:00:00:00:00",
            "ff:ff:ff:ff:ff:ff",
            "01:00:00:00:00:01",
            "02000000000100",
        ):
            with self.subTest(mac=mac):
                self.assertEqual(parse_arp_table(HEADER + row(), mac), ())

    def test_text_and_line_limits_are_fail_closed(self):
        self.assertEqual(parse_arp_table(" " * (MAX_BYTES + 1), MAC), ())
        self.assertEqual(parse_arp_table("\n" * MAX_LINES + row(), MAC), ())
        self.assertEqual(parse_arp_table(HEADER + row() + "\u00e9", MAC), ())
        self.assertEqual(parse_arp_table(None, MAC), ())

    def test_file_read_matches_parser(self):
        with tempfile.TemporaryDirectory(prefix="yutai-address-test-") as directory:
            path = Path(directory) / "arp"
            path.write_text(HEADER + row(), encoding="ascii")
            self.assertEqual(resolve_addresses(MAC, path=path), ("198.51.100.10",))

    def test_missing_unreadable_and_invalid_paths_are_safe(self):
        with tempfile.TemporaryDirectory(prefix="yutai-address-test-") as directory:
            self.assertEqual(resolve_addresses(MAC, path=Path(directory) / "missing"), ())
            self.assertEqual(resolve_addresses(MAC, path=directory), ())
        with patch.object(Path, "open", side_effect=PermissionError("private synthetic detail")):
            self.assertEqual(resolve_addresses(MAC, path="synthetic"), ())
        self.assertEqual(resolve_addresses(MAC, path=None), ())

    def test_file_read_is_bounded_and_binary_decode_fails_closed(self):
        source = Mock()
        source.__enter__ = Mock(return_value=source)
        source.__exit__ = Mock(return_value=False)
        with patch.object(Path, "open", return_value=source):
            source.read.return_value = b"x" * (MAX_BYTES + 1)
            self.assertEqual(resolve_addresses(MAC, path="synthetic"), ())
            source.read.assert_called_once_with(MAX_BYTES + 1)
            source.read.return_value = b"\xff"
            self.assertEqual(resolve_addresses(MAC, path="synthetic"), ())

    def test_invalid_mac_does_not_open_file(self):
        with patch.object(Path, "open") as opened:
            self.assertEqual(resolve_addresses("bad", path="synthetic"), ())
            opened.assert_not_called()


if __name__ == "__main__":
    unittest.main()
