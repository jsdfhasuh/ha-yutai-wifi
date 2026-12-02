"""Private, bounded SQLite notification journal; commit precedes acknowledgement."""

from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import stat


GAP_REASONS = frozenset(
    {
        "communication_unreachable",
        "ownership_changed",
        "journal_unavailable",
        "packet_limit",
        "user_stop",
        "session_interrupted",
    }
)
MAX_ITEMS = 64


class JournalError(ValueError):
    """Only fixed diagnostic codes are exposed."""


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def number(value, boolean=True):
    return (
        (boolean and type(value) is bool)
        or (type(value) is int and abs(value) <= 10**18)
        or (type(value) is float and math.isfinite(value) and abs(value) <= 10**18)
    )


def instance(value):
    return type(value) is int and 1 <= value <= 65535


def _content(clean):
    if not isinstance(clean, dict) or type(clean.get("id")) is not int or not 0 <= clean["id"] <= 2**53 - 1:
        raise JournalError("invalid_notification_identifier")
    method = clean.get("method")
    result = {"method": method}
    if method == "properties_changed" and isinstance(clean.get("properties"), list):
        props = []
        for item in clean["properties"][:MAX_ITEMS]:
            if (
                not isinstance(item, dict)
                or not instance(item.get("siid"))
                or not instance(item.get("piid"))
                or not number(item.get("value"))
            ):
                continue
            prop = {"siid": item["siid"], "piid": item["piid"], "value": item["value"]}
            if "code" in item:
                if type(item["code"]) is not int or not -(2**31) <= item["code"] < 2**31:
                    continue
                prop["code"] = item["code"]
            props.append(prop)
        result["properties"] = props
    elif method == "event_occured" and isinstance(clean.get("event"), dict):
        item = clean["event"]
        if (
            not instance(item.get("siid"))
            or not instance(item.get("eiid"))
            or not isinstance(item.get("arguments"), list)
        ):
            raise JournalError("invalid_event_shape")
        args = [
            {"piid": arg["piid"], "value": arg["value"]}
            for arg in item["arguments"][:MAX_ITEMS]
            if isinstance(arg, dict) and instance(arg.get("piid")) and number(arg.get("value"))
        ]
        result["event"] = {"siid": item["siid"], "eiid": item["eiid"], "arguments": args}
    else:
        raise JournalError("unsupported_notification")
    return result


def _energy(content):
    values = [
        prop["value"]
        for prop in content.get("properties", [])
        if prop["siid"] == 3
        and prop["piid"] == 1
        and number(prop["value"], boolean=False)
        and prop["value"] >= 0
        and prop.get("code", 0) == 0
    ]
    if not values or any(value != values[0] for value in values):
        return None
    return values[0]


class EnergyJournal:
    def __init__(self, path, max_events=100000, max_bytes=32 * 1024 * 1024):
        if type(max_events) is not int or not 1 <= max_events <= 100000:
            raise JournalError("invalid_event_limit")
        if type(max_bytes) is not int or not 256 * 1024 <= max_bytes <= 128 * 1024 * 1024:
            raise JournalError("invalid_capacity_limit")
        self.path = Path(path)
        if not self.path.parent.is_dir() or self.path.is_symlink():
            raise JournalError("invalid_journal_path")
        if self.path.exists():
            if not stat.S_ISREG(self.path.stat().st_mode):
                raise JournalError("invalid_journal_path")
        else:
            fd = os.open(
                self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600
            )
            os.close(fd)
        self.max_events = max_events
        self.max_bytes = max_bytes
        self.closed = False
        self._db = sqlite3.connect(str(self.path), timeout=1.0, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA journal_mode=DELETE")
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA trusted_schema=OFF")
            page_size = self._db.execute("PRAGMA page_size").fetchone()[0]
            maximum = self._db.execute("PRAGMA max_page_count=" + str(max_bytes // page_size)).fetchone()[0]
            if maximum * page_size > max_bytes:
                raise JournalError("existing_journal_exceeds_limit")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise JournalError("unsupported_journal_schema")
            if version == 0:
                if self._db.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]:
                    raise JournalError("unsupported_journal_schema")
                self._db.execute("BEGIN IMMEDIATE")
                self._db.execute(
                    "CREATE TABLE state (singleton INTEGER PRIMARY KEY CHECK(singleton=1), salt BLOB NOT NULL, receipts INTEGER NOT NULL, duplicates INTEGER NOT NULL)"
                )
                self._db.execute("INSERT INTO state VALUES (1, ?, 0, 0)", (secrets.token_bytes(32),))
                self._db.execute(
                    "CREATE TABLE events (sequence INTEGER PRIMARY KEY, id_hash BLOB NOT NULL, content_hash BLOB NOT NULL, observed_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, occurrences INTEGER NOT NULL, conflict INTEGER NOT NULL CHECK(conflict IN (0,1)), payload TEXT NOT NULL, UNIQUE(id_hash,content_hash))"
                )
                self._db.execute("CREATE INDEX event_identifier ON events(id_hash)")
                self._db.execute(
                    "CREATE TABLE energy_values (event_sequence INTEGER PRIMARY KEY REFERENCES events(sequence), value_json TEXT NOT NULL)"
                )
                self._db.execute(
                    "CREATE TABLE gaps (sequence INTEGER PRIMARY KEY, opened_at TEXT NOT NULL, reason TEXT NOT NULL, recovered_at TEXT)"
                )
                self._db.execute("PRAGMA user_version=1")
                self._commit()
            if self._db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise JournalError("journal_integrity_failed")
            self._salt = self._db.execute("SELECT salt FROM state WHERE singleton=1").fetchone()[0]
            if not isinstance(self._salt, bytes) or len(self._salt) != 32:
                raise JournalError("invalid_journal_metadata")
        except Exception:
            self._db.close()
            self.closed = True
            raise JournalError("journal_initialization_failed") from None

    def _commit(self):
        self._db.commit()

    def _rollback(self):
        if self._db.in_transaction:
            self._db.rollback()

    def record_notification(self, clean):
        if self.closed:
            raise JournalError("journal_closed")
        content = _content(clean)
        encoded = json.dumps(content, sort_keys=True, separators=(",", ":"), allow_nan=False)
        identifier_hash = hmac.digest(self._salt, clean["id"].to_bytes(8, "big"), "sha256")
        content_hash = hashlib.sha256(encoded.encode("ascii")).digest()
        now = utc()
        try:
            self._db.execute("BEGIN IMMEDIATE")
            receipts = self._db.execute("SELECT receipts FROM state WHERE singleton=1").fetchone()[0]
            if receipts >= self.max_events * 4:
                raise JournalError("journal_receipt_limit")
            previous = self._db.execute(
                "SELECT sequence, conflict FROM events WHERE id_hash=? AND content_hash=?",
                (identifier_hash, content_hash),
            ).fetchone()
            duplicate = previous is not None
            conflict = (
                bool(previous["conflict"])
                if duplicate
                else bool(
                    self._db.execute(
                        "SELECT 1 FROM events WHERE id_hash=? LIMIT 1", (identifier_hash,)
                    ).fetchone()
                )
            )
            if duplicate:
                sequence = previous["sequence"]
                self._db.execute(
                    "UPDATE events SET occurrences=occurrences+1,last_seen_at=? WHERE sequence=?",
                    (now, sequence),
                )
                self._db.execute(
                    "UPDATE state SET receipts=receipts+1,duplicates=duplicates+1 WHERE singleton=1"
                )
            else:
                count = self._db.execute("SELECT count(*) FROM events").fetchone()[0]
                pages = self._db.execute("PRAGMA page_count").fetchone()[0]
                page_size = self._db.execute("PRAGMA page_size").fetchone()[0]
                if count >= self.max_events or pages * page_size >= self.max_bytes - 65536:
                    raise JournalError("journal_capacity_reached")
                if conflict:
                    self._db.execute("UPDATE events SET conflict=1 WHERE id_hash=?", (identifier_hash,))
                cursor = self._db.execute(
                    "INSERT INTO events (id_hash,content_hash,observed_at,last_seen_at,occurrences,conflict,payload) VALUES (?,?,?,?,1,?,?)",
                    (identifier_hash, content_hash, now, now, int(conflict), encoded),
                )
                sequence = cursor.lastrowid
                energy = _energy(content)
                if energy is not None:
                    self._db.execute(
                        "INSERT INTO energy_values VALUES (?,?)",
                        (sequence, json.dumps(energy, allow_nan=False)),
                    )
                self._db.execute("UPDATE state SET receipts=receipts+1 WHERE singleton=1")
            self._commit()
            return {
                "committed": True,
                "duplicate": duplicate,
                "conflict": conflict,
                "energy_value": _energy(content) if not duplicate and not conflict else None,
            }
        except JournalError:
            self._rollback()
            raise
        except Exception:
            self._rollback()
            raise JournalError("journal_write_failed") from None

    def record_gap(self, reason):
        if reason not in GAP_REASONS:
            raise JournalError("invalid_gap_reason")
        try:
            self._db.execute("BEGIN IMMEDIATE")
            existing = self._db.execute(
                "SELECT sequence FROM gaps WHERE reason=? AND recovered_at IS NULL", (reason,)
            ).fetchone()
            if existing is None:
                if self._db.execute("SELECT count(*) FROM gaps").fetchone()[0] >= 1024:
                    raise JournalError("gap_limit")
                self._db.execute("INSERT INTO gaps (opened_at,reason) VALUES (?,?)", (utc(), reason))
            self._commit()
        except Exception:
            self._rollback()
            raise JournalError("gap_write_failed") from None

    def resolve_gap(self, reason="communication_unreachable"):
        if reason not in GAP_REASONS:
            raise JournalError("invalid_gap_reason")
        try:
            self._db.execute("BEGIN IMMEDIATE")
            self._db.execute(
                "UPDATE gaps SET recovered_at=? WHERE reason=? AND recovered_at IS NULL", (utc(), reason)
            )
            self._commit()
        except Exception:
            self._rollback()
            raise JournalError("gap_write_failed") from None

    def snapshot(self, active=False, degraded=False):
        if self.closed:
            raise JournalError("journal_closed")
        try:
            energy = self._db.execute(
                "SELECT e.observed_at,v.value_json FROM energy_values v JOIN events e ON e.sequence=v.event_sequence WHERE e.conflict=0 ORDER BY e.sequence DESC LIMIT 1"
            ).fetchone()
            latest = json.loads(energy["value_json"]) if energy else None
            if latest is not None and not number(latest, boolean=False):
                raise JournalError("invalid_saved_energy")
            state = self._db.execute("SELECT receipts,duplicates FROM state WHERE singleton=1").fetchone()
            unique = self._db.execute("SELECT count(*) FROM events").fetchone()[0]
            conflicts = self._db.execute(
                "SELECT count(DISTINCT id_hash) FROM events WHERE conflict=1"
            ).fetchone()[0]
            gap_count = self._db.execute("SELECT count(*) FROM gaps").fetchone()[0]
            gap = self._db.execute(
                "SELECT opened_at,reason,recovered_at FROM gaps ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            gap_open = bool(
                self._db.execute("SELECT 1 FROM gaps WHERE recovered_at IS NULL LIMIT 1").fetchone()
            )
            return {
                "schema_version": 1,
                "latest_value": latest,
                "latest_observed_at": energy["observed_at"] if energy else None,
                "unique_count": unique,
                "duplicate_count": state["duplicates"],
                "conflict_count": conflicts,
                "gap_count": gap_count,
                "last_gap_at": gap["opened_at"] if gap else None,
                "last_gap_reason": gap["reason"] if gap else None,
                "last_gap_recovered_at": gap["recovered_at"] if gap else None,
                "gap_open": gap_open,
                "active": bool(active),
                "degraded": bool(degraded or gap_open or conflicts),
                "updated_at": utc(),
                "semantics": "latest_raw_notification_not_total",
                "unit": "kWh",
            }
        except Exception:
            raise JournalError("snapshot_read_failed") from None

    def close(self):
        if not self.closed:
            self._rollback()
            self._db.close()
            self.closed = True
