"""Check real storage with synthetic authenticated notification content."""

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from custom_components.yutai_wifi.energy_periods import MeterJournal, period_totals
from custom_components.yutai_wifi.energy_session import Attention, Peer


def event(identifier, value):
    return {
        "id": identifier,
        "method": "properties_changed",
        "params": [{"siid": 3, "piid": 1, "value": value}],
    }


class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "energy.sqlite3"
        self.zone = timezone.utc
        self.book = MeterJournal(self.path, self.zone)
        self.addCleanup(lambda: self.book.close())
        self.sock = Mock()
        self.peer = Peer(self.sock, "12" * 16, 1, self.book, lambda: None)
        self.peer.did = 42
        self.peer.identity_verified = True
        self.sock.recv.return_value = bytes(48)

    def incoming(self, identifier, value):
        with patch(
            "custom_components.yutai_wifi.energy_wire.decode_message", return_value=event(identifier, value)
        ):
            self.peer.receive()

    def test_commit_before_ack_and_duplicate_after_restart(self):
        observed = []
        self.peer.send = lambda ack: observed.append(
            (ack["id"], period_totals(self.path, self.zone)["today"])
        )
        self.incoming(20, 0.01)
        self.book.close()
        self.book = self.peer.book = MeterJournal(self.path, self.zone)
        self.incoming(20, 0.01)
        self.incoming(21, 0.01)
        self.assertEqual(observed, [(20, 0.01), (20, 0.01), (21, 0.02)])
        with self.assertRaises(Attention):
            self.incoming(21, 0.03)
        self.assertEqual(period_totals(self.path, self.zone)["month"], 0.01)

    def test_no_ack_on_storage_failure_or_unverified_identity(self):
        self.peer.send = Mock()
        self.peer.identity_verified = False
        self.incoming(3, 0.02)
        self.peer.identity_verified = True
        self.book.record_notification = Mock(side_effect=sqlite3.OperationalError())
        with self.assertRaises(sqlite3.OperationalError):
            self.incoming(3, 0.02)
        self.peer.send.assert_not_called()

    def test_periods_at_local_month_boundary_and_after_compaction(self):
        zone = ZoneInfo("America/New_York")
        self.book.zone = zone
        self.peer.send = Mock()
        for i, stamp in enumerate(("2025-07-01T03:59:59.000+00:00", "2025-07-01T04:00:00.000+00:00")):
            with patch("custom_components.yutai_wifi.energy_journal.utc", return_value=stamp):
                self.incoming(i, 0.01)
        self.book._compacted = None
        self.book.compact()
        at = datetime.fromisoformat("2025-07-01T12:00:00+00:00")
        self.assertEqual(period_totals(self.path, zone, at)["month_samples"], 1)

    def test_lost_ownership_never_acks_or_unsubscribes_other_owner(self):
        self.peer.accepted = True
        self.sock.recv.return_value = bytes(32)
        with patch(
            "custom_components.yutai_wifi.energy_wire.parse_probe",
            return_value={"timestamp": 10, "subscription_markers": True, "sub_ts": self.peer.stamp - 1},
        ):
            with self.assertRaisesRegex(Attention, "ownership_changed"):
                self.peer.receive()
        self.assertFalse(self.peer.accepted)
        self.sock.send.assert_not_called()
