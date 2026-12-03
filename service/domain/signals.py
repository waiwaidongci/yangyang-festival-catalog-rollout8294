"""Entity observations, deduplication and event-time aggregates."""
from dataclasses import dataclass
from statistics import median

from ..codec import decode, encode, payload_hash
from ..errors import ServiceError
from .revisions import identifier, number


@dataclass(frozen=True)
class Observation:
    key: str
    subject: str
    kind: str
    time: int
    value: int
    details: dict

    @classmethod
    def parse(cls, data):
        details = data.get("details", {})
        if not isinstance(details, dict) or len(encode(details)) > 4096:
            raise ValueError("Observation details must be a small object")
        return cls(identifier(data["event"]), identifier(data["subject"]), identifier(data["kind"]),
                   number(data["time"]), number(data["value"], -1000000, 1000000), details)

    def body(self):
        return {"event": self.key, "subject": self.subject, "kind": self.kind,
                "time": self.time, "value": self.value, "details": self.details}


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS observation (
            event TEXT PRIMARY KEY,
            subject TEXT NOT NULL,
            kind TEXT NOT NULL,
            at INTEGER NOT NULL,
            value INTEGER NOT NULL,
            details TEXT NOT NULL,
            fingerprint TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS observation_window
        ON observation(subject, kind, at, event)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS signal_watermark (
            kind TEXT PRIMARY KEY, closed_before INTEGER NOT NULL
        )
    """)


def watermark(db, kind):
    row = db.execute("SELECT closed_before FROM signal_watermark WHERE kind=?", (identifier(kind),)).fetchone()
    return row[0] if row else 0


def advance(db, kind, closed_before, expected):
    previous = watermark(db, kind)
    edge = number(closed_before)
    if number(expected) != previous or edge < previous:
        raise ServiceError(409, "watermark_changed", "Watermark must advance from its current value")
    db.execute(
        """INSERT INTO signal_watermark VALUES (?,?)
           ON CONFLICT(kind) DO UPDATE SET closed_before=excluded.closed_before""",
        (kind, edge),
    )
    return {"kind": kind, "closed_before": edge, "advanced": edge > previous}


def append(db, data, allowed):
    entry = Observation.parse(data)
    if entry.kind not in allowed:
        raise ValueError("Unsupported observation kind")
    digest = payload_hash(entry.body())
    row = db.execute("SELECT fingerprint FROM observation WHERE event=?", (entry.key,)).fetchone()
    if row:
        if row["fingerprint"] != digest:
            raise ServiceError(409, "event_changed", "Observation identifier already has a different payload")
        return {"event": entry.key, "inserted": False}
    if entry.time < watermark(db, entry.kind):
        raise ServiceError(409, "window_closed", "Observation arrived after the event-time window closed")
    db.execute(
        "INSERT INTO observation VALUES (?,?,?,?,?,?,?)",
        (entry.key, entry.subject, entry.kind, entry.time, entry.value, encode(entry.details), digest),
    )
    return {"event": entry.key, "inserted": True}


def read_one(db, key):
    row = db.execute("SELECT * FROM observation WHERE event=?", (identifier(key),)).fetchone()
    if row is None:
        raise ServiceError(404, "event_missing", "No such observation")
    return Observation(row["event"], row["subject"], row["kind"], row["at"], row["value"],
                       decode(row["details"].encode())).body()


def window(db, subject, kind, start, end, limit=250):
    if number(end) < number(start):
        raise ValueError("Window end precedes its start")
    rows = db.execute(
        """SELECT event,at,value,details FROM observation WHERE subject=? AND kind=? AND at>=? AND at<=?
           ORDER BY at DESC, event DESC LIMIT ?""",
        (identifier(subject), identifier(kind), start, end, number(limit, 1, 1000)),
    )
    return [{"event": row["event"], "time": row["at"], "value": row["value"],
             "details": decode(row["details"].encode())} for row in rows]


def summarize(rows):
    if not rows:
        return {"count": 0, "total": 0, "median": None, "minimum": None, "maximum": None, "latest": None}
    values = [row["value"] for row in rows]
    return {"count": len(values), "total": sum(values), "median": median(values),
            "minimum": min(values), "maximum": max(values), "latest": max(row["time"] for row in rows)}


def diagnostics(db, data, allowed):
    kind = identifier(data["kind"])
    if kind not in allowed:
        raise ValueError("Unsupported diagnostic kind")
    rows = window(db, data["subject"], kind, data["start"], data["end"], data.get("limit", 100))
    return {"kind": kind, "watermark": watermark(db, kind), "aggregate": summarize(rows),
            "events": [row["event"] for row in rows]}


def tied_maximum(rows):
    if not rows:
        return []
    highest = max(row["value"] for row in rows)
    return sorted(row["event"] for row in rows if row["value"] == highest)


def event_page(db, data, allowed):
    kind = identifier(data["kind"])
    if kind not in allowed:
        raise ValueError("Unsupported export kind")
    before = number(data["before"], 1)
    limit = number(data.get("limit", 20), 1, 100)
    rows = db.execute(
        """SELECT event FROM observation WHERE kind=? AND at<?
           ORDER BY at DESC, event DESC LIMIT ?""", (kind, before, limit),
    )
    events = [read_one(db, r["event"]) for r in rows]
    return {"kind": kind, "events": events, "closed_before": watermark(db, kind)}
