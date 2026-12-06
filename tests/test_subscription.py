"""Check real storage with synthetic authenticated notification content."""

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from custom_components.yutai_wifi.energy_periods import MeterJournal, period_totals
from custom_components.yutai_wifi.energy_session import Attention, Peer, monitor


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

    def prepare_registration(self):
        for table in ("subscriber", "pending_subscriber"):
            self.book._db.execute(f"CREATE TABLE {table}(slot INTEGER PRIMARY KEY, stamp INTEGER NOT NULL)")
        self.book._db.execute("INSERT INTO subscriber VALUES(1,1234)")
        self.peer.probe = Mock()
        self.peer.rpc = Mock(
            side_effect=lambda method, *args: (
                {"mac": "020000000001", "model": "yutai.plug.jdls1"} if method == "miIO.info" else {"code": 0}
            )
        )

    def marker(self, stamp):
        return {
            "sub_ts": stamp,
            "sub_type": 1,
            "wildcard_support": True,
            "timestamp": 123,
            "subscription_markers": True,
        }

    def test_uncertain_registration_keeps_both_previous_and_attempted_stamps(self):
        self.prepare_registration()
        self.peer.wait = Mock(return_value=self.marker(1234))
        self.peer.rpc.side_effect = [{"mac": "020000000001", "model": "yutai.plug.jdls1"}, TimeoutError()]
        with self.assertRaises(TimeoutError):
            self.peer.subscribe("020000000001", lambda: False, self.book)
        pending = self.book._db.execute("SELECT stamp FROM pending_subscriber").fetchone()[0]
        self.assertEqual(self.book._db.execute("SELECT stamp FROM subscriber").fetchone()[0], 1234)
        self.assertEqual(pending, self.peer.stamp)

    def test_hold_rechecks_foreign_owner_without_registering(self):
        self.prepare_registration()
        self.peer.wait = Mock(return_value=self.marker(1235))
        with self.assertRaisesRegex(Attention, "ownership_changed"):
            self.peer.subscribe("020000000001", lambda: False, self.book, check_owner=True)
        self.assertEqual([c.args[0] for c in self.peer.rpc.call_args_list], ["miIO.info"])

    def test_reconnect_after_long_silence_and_all_ones(self):
        self.peer.accepted = True
        self.peer.last_contact -= 181
        self.sock.recv.return_value = bytes(32)
        with patch(
            "custom_components.yutai_wifi.energy_wire.parse_probe", return_value=self.marker(0xFFFFFFFF)
        ):
            with self.assertRaisesRegex(ConnectionError, "registration_cleared"):
                self.peer.receive()
        self.assertFalse(self.peer.accepted)

    def test_client_relative_marker_while_online_does_not_reclaim(self):
        self.peer.accepted = True
        self.sock.recv.return_value = bytes(32)
        with patch(
            "custom_components.yutai_wifi.energy_wire.parse_probe", return_value=self.marker(0xFFFFFFFF)
        ):
            with self.assertRaisesRegex(Attention, "ownership_changed"):
                self.peer.receive()
        self.prepare_registration()
        self.peer.wait = Mock(return_value=self.marker(0xFFFFFFFF))
        with self.assertRaisesRegex(Attention, "ownership_changed"):
            self.peer.subscribe(
                "020000000001", lambda: False, self.book, check_owner=True, recover_missing=False
            )
        self.assertEqual([c.args[0] for c in self.peer.rpc.call_args_list], ["miIO.info"])

    def test_persisted_contention_survives_restart_without_a_second_claim(self):
        self.prepare_registration()
        hold = self.path.parent / "attention"
        hold.write_text("wait_for_owner")
        stopped = Event()

        def publish(data):
            if data["status"] == "ownership_changed" and rpc.called:
                stopped.set()

        with (
            patch("custom_components.yutai_wifi.energy_session.socket.socket"),
            patch.object(Peer, "probe"),
            patch.object(Peer, "wait", return_value=self.marker(0xFFFFFFFF)),
            patch.object(Peer, "rpc", side_effect=self.peer.rpc.side_effect) as rpc,
        ):
            monitor(self.path, self.zone, lambda: ("127.0.0.1", "020000000001", "12" * 16), stopped, publish)
        self.assertEqual([c.args[0] for c in rpc.call_args_list], ["miIO.info"])
        self.assertEqual(hold.read_text(), "wait_for_owner")

    def test_restart_recovers_legacy_hold_with_existing_readings(self):
        self.prepare_registration()
        self.peer.send = Mock()
        self.incoming(1, 0.08)
        self.book.record_gap("ownership_changed")
        hold = self.path.parent / "attention"
        hold.write_text("ownership_changed")
        stopped = Event()
        seen = []

        def publish(data):
            seen.append(data)
            if data["status"] == "subscribed":
                stopped.set()

        with (
            patch("custom_components.yutai_wifi.energy_session.socket.socket"),
            patch.object(Peer, "probe"),
            patch.object(Peer, "wait", return_value=self.marker(0xFFFFFFFF)),
            patch.object(Peer, "rpc", side_effect=self.peer.rpc.side_effect) as rpc,
        ):
            monitor(self.path, self.zone, lambda: ("127.0.0.1", "020000000001", "12" * 16), stopped, publish)
        self.assertEqual([c.args[0] for c in rpc.call_args_list], ["miIO.info", "miIO.sub", "miIO.unsub"])
        self.assertFalse(hold.exists())
        self.assertFalse(self.book.snapshot()["gap_open"])
        self.assertEqual(seen[-1]["today"], 0.08)
