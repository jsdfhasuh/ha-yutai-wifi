"""Authenticated, single-peer JDLS1 subscription; runs on its own worker thread."""

import os
import secrets
import socket
import struct
import time

from . import energy_wire as wire
from .client import normalize_mac
from .energy_periods import MeterJournal, period_totals
from .models import JDLS1


class Attention(Exception):
    """A condition that needs an explicit user decision."""


class Peer:
    def __init__(self, sock, token, client_id, book, on_energy):
        self.sock = sock
        self.token = bytes.fromhex(token)
        self.client_id = client_id
        self.book = book
        self.on_energy = on_energy
        self.did = None
        self.identity_verified = False
        self.accepted = False
        self.stamp = int(time.time())
        self.params = dict(version="2.0", did=str(client_id), update_ts=self.stamp, sub_method=".")
        self.clock = 0
        self.clock_at = time.monotonic()
        self.last_contact = self.clock_at

    def probe(self):
        self.sock.send(wire.build_mdid_probe(self.client_id))

    def send(self, message):
        stamp = self.clock + int(time.monotonic() - self.clock_at)
        self.sock.send(wire.encode_message(message, self.token, self.did, stamp))

    def receive(self):
        try:
            packet = self.sock.recv(wire.MAX_PACKET_BYTES + 1)
        except socket.timeout:
            return None
        if len(packet) == 32:
            candidate = struct.unpack_from(">Q", packet, 4)[0]
            try:
                probe = wire.parse_probe(packet, self.did or candidate)
            except wire.WireError:
                return None
            self.did = candidate
            self.clock = probe["timestamp"]
            self.clock_at = self.last_contact = time.monotonic()
            if self.accepted and probe["subscription_markers"] and probe["sub_ts"] != self.stamp:
                self.accepted = False
                if probe["sub_ts"] == 0:
                    raise ConnectionError("registration_cleared")
                raise Attention("ownership_changed")
            return "probe", probe
        if not self.did:
            return None
        try:
            message = wire.decode_message(packet, self.token, self.did)
        except wire.WireError:
            return None
        self.last_contact = time.monotonic()
        clean = wire.sanitize_notification(message, self.did)
        if clean is not None and self.identity_verified:
            committed = self.book.record_notification(clean)
            self.send({"id": clean["id"], "result": {"code": 0}})
            if committed["conflict"]:
                raise Attention("conflict")
            if committed["energy_value"] is not None:
                self.on_energy()
            return None
        return "reply", message

    def wait(self, kind, stopped, request_id=None, timeout=4):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not stopped():
            result = self.receive()
            if not result or result[0] != kind:
                continue
            value = result[1]
            if kind == "probe":
                return value
            if type(value.get("id")) is int and value["id"] == request_id and "method" not in value:
                if "error" in value or not isinstance(value.get("result"), dict):
                    raise Attention("request_rejected")
                return value["result"]
        raise TimeoutError()

    def rpc(self, method, params, stopped):
        identifier = secrets.randbelow(2**30) + 1
        self.send({"id": identifier, "method": method, "params": params})
        return self.wait("reply", stopped, identifier)

    def subscribe(self, mac, stopped, book):
        self.probe()
        probe = self.wait("probe", stopped)
        if not probe["wildcard_support"]:
            raise Attention("unsupported_firmware")
        identity = self.rpc("miIO.info", [], stopped)
        try:
            matches = normalize_mac(identity.get("mac", "")) == normalize_mac(mac)
        except (ValueError, AttributeError, TypeError):
            matches = False
        if identity.get("model") != JDLS1.model or not matches:
            raise Attention("wrong_device")
        self.identity_verified = True
        previous = book._db.execute("SELECT stamp FROM subscriber WHERE slot=1").fetchone()
        if previous and probe["sub_ts"] not in (0, previous[0]):
            raise Attention("ownership_changed")
        # Persist the attempted registration first so a host crash can recover the same owner.
        book._db.execute("INSERT OR REPLACE INTO subscriber VALUES (1,?)", (self.stamp,))
        reply = self.rpc("miIO.sub", self.params, stopped)
        if type(reply.get("code")) is not int or reply["code"] != 0:
            raise Attention("request_rejected")
        self.accepted = True

    def unsubscribe(self):
        self.probe()
        self.wait("probe", lambda: False, timeout=2)
        reply = self.rpc("miIO.unsub", self.params, lambda: False)
        if type(reply.get("code")) is not int or reply["code"] != 0:
            raise Attention("unsubscribe_uncertain")
        self.accepted = False
        self.book._db.execute("DELETE FROM subscriber WHERE slot=1")


def monitor(path, zone, credentials, stopped, publish, *, reset=False):
    """Own the socket and SQLite connection until disabled or HA stops."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    attention = path.parent / "attention"
    if attention.exists() and not reset:
        publish(dict(status=attention.read_text(), **period_totals(path, zone)))
        return
    book = MeterJournal(path, zone)

    def update(status):
        snap = book.snapshot()
        publish(
            dict(
                status=status,
                last_gap_at=snap["last_gap_at"],
                last_gap_reason=snap["last_gap_reason"],
                timezone=str(zone),
                **period_totals(path, zone),
            )
        )

    try:
        book._db.execute(
            "CREATE TABLE IF NOT EXISTS subscriber (slot INTEGER PRIMARY KEY, stamp INTEGER NOT NULL)"
        )
        book._db.execute("CREATE TABLE IF NOT EXISTS client (slot INTEGER PRIMARY KEY, id TEXT NOT NULL)")
        book._db.execute("INSERT OR IGNORE INTO client VALUES(1,?)", (str(secrets.randbelow(2**64 - 1) + 1),))
        client_id = int(book._db.execute("SELECT id FROM client WHERE slot=1").fetchone()[0])
        if reset:
            book._db.execute("DELETE FROM subscriber WHERE slot=1")
            attention.unlink(missing_ok=True)
        if book._db.execute("SELECT 1 FROM subscriber").fetchone() or book.snapshot()["unique_count"]:
            book.record_gap("session_interrupted")
        while not stopped.is_set():
            update("connecting")
            address, mac, token = credentials()
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    sock.settimeout(0.5)
                    sock.connect((address, 54321))
                    peer = Peer(sock, token, client_id, book, lambda: update("subscribed"))
                    peer.subscribe(mac, stopped.is_set, book)
                    book.resolve_gap("user_stop")
                    book.resolve_gap("session_interrupted")
                    book.resolve_gap("communication_unreachable")
                    update("subscribed")
                    next_probe = time.monotonic() + 30
                    try:
                        while not stopped.is_set():
                            if time.monotonic() >= next_probe:
                                if credentials()[0] != address or time.monotonic() - peer.last_contact >= 180:
                                    raise ConnectionError()
                                peer.probe()
                                update("subscribed")
                                next_probe = time.monotonic() + 30
                            peer.receive()
                    finally:
                        if peer.accepted and stopped.is_set():
                            peer.unsubscribe()
            except OSError:
                if stopped.is_set():
                    break
                book.record_gap("communication_unreachable")
                update("disconnected")
                stopped.wait(30)
    except Attention as error:
        reason = str(error)
        if reason == "ownership_changed":
            book.record_gap("ownership_changed")
        temp = attention.with_suffix(".tmp")
        temp.write_text(reason)
        os.replace(temp, attention)
        update(reason)
    finally:
        book.close()
