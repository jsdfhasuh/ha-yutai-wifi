"""Period totals of received JDLS1 increments in the Home Assistant time zone."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3

from .energy_journal import EnergyJournal, utc


class MeterJournal(EnergyJournal):
    """Keep recent packets for replay detection and compact older readings by day."""

    def __init__(self, path, zone):
        self.zone = zone
        super().__init__(path)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS days(day TEXT PRIMARY KEY, kwh TEXT NOT NULL, samples INTEGER NOT NULL)"
        )
        self._db.execute("CREATE TABLE IF NOT EXISTS installation(started TEXT NOT NULL)")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS archived_latest(slot INTEGER PRIMARY KEY, at TEXT NOT NULL, value TEXT NOT NULL)"
        )
        self._db.execute(
            "INSERT INTO installation SELECT ? WHERE NOT EXISTS(SELECT 1 FROM installation)", (utc(),)
        )
        self._compacted = None
        self.compact()

    def compact(self):
        now = datetime.now(timezone.utc)
        if self._compacted == now.date():
            return
        cutoff = (now - timedelta(days=8)).isoformat(timespec="milliseconds")
        db = self._db
        db.execute("BEGIN IMMEDIATE")
        try:
            # Still-repeated messages keep their identity until eight quiet days.
            db.execute("CREATE TEMP TABLE IF NOT EXISTS aged(seq INTEGER PRIMARY KEY)")
            db.execute("DELETE FROM aged")
            db.execute("INSERT INTO aged SELECT sequence FROM events WHERE last_seen_at<?", (cutoff,))
            days = {}
            for at, raw in db.execute(
                "SELECT e.observed_at,v.value_json FROM aged a JOIN events e ON e.sequence=a.seq JOIN energy_values v ON v.event_sequence=a.seq WHERE e.conflict=0"
            ):
                day = datetime.fromisoformat(at).astimezone(self.zone).date().isoformat()
                val, n = days.get(day, (Decimal(0), 0))
                days[day] = val + Decimal(raw), n + 1
            for day, (val, n) in days.items():
                old = db.execute("SELECT kwh,samples FROM days WHERE day=?", (day,)).fetchone()
                if old:
                    val, n = val + Decimal(old[0]), n + old[1]
                db.execute("INSERT OR REPLACE INTO days VALUES(?,?,?)", (day, str(val), n))
            last = db.execute(
                "SELECT e.observed_at,v.value_json FROM aged a JOIN events e ON e.sequence=a.seq JOIN energy_values v ON v.event_sequence=a.seq WHERE e.conflict=0 ORDER BY e.observed_at DESC LIMIT 1"
            ).fetchone()
            if last:
                db.execute(
                    "INSERT INTO archived_latest VALUES(1,?,?) ON CONFLICT(slot) DO UPDATE SET at=excluded.at,value=excluded.value WHERE excluded.at>at",
                    tuple(last),
                )
            db.execute("DELETE FROM energy_values WHERE event_sequence IN (SELECT seq FROM aged)")
            db.execute("DELETE FROM events WHERE sequence IN (SELECT seq FROM aged)")
            db.execute(
                "UPDATE state SET receipts=(SELECT coalesce(sum(occurrences),0) FROM events) WHERE singleton=1"
            )
            db.execute("DELETE FROM gaps WHERE recovered_at IS NOT NULL AND recovered_at<?", (cutoff,))
            db.commit()
            self._compacted = now.date()
        except BaseException:
            db.rollback()
            raise

    def record_notification(self, clean):
        self.compact()
        return super().record_notification(clean)


def period_totals(path, zone, now=None):
    result = {
        "today": None,
        "month": None,
        "today_samples": 0,
        "month_samples": 0,
        "latest_value": None,
        "latest_observed_at": None,
        "started_at": None,
    }
    if not path.is_file():
        return result
    day = (now or datetime.now(zone)).astimezone(zone).date()
    month = day.replace(day=1)
    start = (
        datetime.combine(month, datetime.min.time(), tzinfo=zone)
        .astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
    )
    end = (
        datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=zone)
        .astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
    )
    db = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=3)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        result["started_at"] = db.execute("SELECT started FROM installation").fetchone()[0]
        sums = {"today": Decimal(0), "month": Decimal(0)}

        def add(ymd, v, n):
            sums["month"] += Decimal(v)
            result["month_samples"] += n
            if ymd == str(day):
                sums["today"] += Decimal(v)
                result["today_samples"] += n

        for ymd, v, n in db.execute(
            "SELECT day,kwh,samples FROM days WHERE day BETWEEN ? AND ?", (str(month), str(day))
        ):
            add(ymd, v, n)
        for at, v in db.execute(
            "SELECT e.observed_at,v.value_json FROM energy_values v JOIN events e ON e.sequence=v.event_sequence WHERE e.conflict=0 AND e.observed_at>=? AND e.observed_at<?",
            (start, end),
        ):
            add(str(datetime.fromisoformat(at).astimezone(zone).date()), v, 1)
        for k in sums:
            if result[k + "_samples"]:
                result[k] = float(sums[k])
        last = db.execute(
            "SELECT at,value FROM archived_latest UNION ALL SELECT e.observed_at,v.value_json FROM energy_values v JOIN events e ON e.sequence=v.event_sequence WHERE e.conflict=0 ORDER BY 1 DESC LIMIT 1"
        ).fetchone()
        if last:
            result.update(latest_observed_at=last[0], latest_value=float(last[1]))
        return result
    finally:
        db.close()
