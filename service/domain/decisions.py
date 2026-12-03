"""Record delivered output, verify its provenance and close it with a disposition."""
from ..codec import decode, encode, payload_hash
from ..errors import ServiceError
from .revisions import identifier, load, number


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS delivered_decision (
            decision TEXT PRIMARY KEY,
            key TEXT NOT NULL,
            created INTEGER NOT NULL,
            request_hash TEXT NOT NULL,
            sources TEXT NOT NULL,
            body TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS disposition (
            decision TEXT PRIMARY KEY,
            decided INTEGER NOT NULL,
            state TEXT NOT NULL,
            note TEXT NOT NULL,
            FOREIGN KEY(decision) REFERENCES delivered_decision(decision)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS delivered_schedule ON delivered_decision(key,created,decision)
    """)


def read(db, key):
    row = db.execute(
        """SELECT d.*, x.decided, x.state, x.note FROM delivered_decision d
           LEFT JOIN disposition x ON d.decision=x.decision WHERE d.decision=?""",
        (identifier(key),),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "decision_missing", "No decision has been delivered with this identifier")
    status = None if row["state"] is None else {
        "state": row["state"], "note": row["note"], "time": row["decided"],
    }
    return {"decision": row["decision"], "key": row["key"], "created": row["created"],
            "request_hash": row["request_hash"], "sources": decode(row["sources"].encode())["items"],
            "body": decode(row["body"].encode()), "disposition": status}


def commit(db, key, created, request, snapshots, body):
    decision = identifier(request["decision"])
    key = identifier(key)
    if type(body) is not dict:
        raise ValueError("A decision body must be an object")
    digest = payload_hash(request)
    known = db.execute(
        "SELECT request_hash,key FROM delivered_decision WHERE decision=?", (decision,),
    ).fetchone()
    if known:
        if (known["key"], known["request_hash"]) != (key, digest):
            raise ServiceError(409, "decision_changed", "Decision identifier already binds a different request")
        return out(db, decision, False)
    if len({(item.namespace, item.key) for item in snapshots}) != len(snapshots):
        raise ValueError("A deliverable can cite only one release per named source")
    db.execute("INSERT INTO delivered_decision VALUES (?,?,?,?,?,?)",
               (decision, key, number(created), digest,
                encode({"items": [source.reference() for source in snapshots]}), encode(body)))
    return out(db, decision, True)


def stale_sources(db, record):
    changes = []
    for source in record["sources"]:
        current = load(db, source["namespace"], source["key"])
        if source["generation"] != current.generation:
            changes.append({"old": source, "now": current.reference()})
    return changes


def out(db, decision, inserted):
    result = read(db, decision)
    stale = stale_sources(db, result)
    return result["body"] | {"decision": decision, "inserted": inserted,
                            "sources": result["sources"], "stale": bool(stale)}


def reuse(db, request):
    name = identifier(request["decision"])
    if db.execute("SELECT 1 FROM delivered_decision WHERE decision=?", (name,)).fetchone():
        result = read(db, name)
        if result["request_hash"] != payload_hash(request):
            raise ServiceError(409, "decision_changed", "Decision already binds a different request")
        return out(db, name, False)
    return None


def finish(db, data, permitted, require_fresh=True):
    record = read(db, data["decision"])
    state = data["state"]
    note = data.get("note", "")
    when = number(data["time"], record["created"])
    if state not in permitted or not isinstance(note, str) or len(note) > 240:
        raise ValueError("Provide a permitted disposition and a note no longer than 240 characters")
    existing = record["disposition"]
    new = {"state": state, "time": when, "note": note}
    if existing:
        if existing != new:
            raise ServiceError(409, "decision_closed", "This decision already has a different disposition")
        return {"decision": record["decision"], "closed": False, "disposition": existing}
    if require_fresh and stale_sources(db, record):
        raise ServiceError(409, "stale_decision", "Referenced sources have moved; issue a new decision")
    db.execute(
        "INSERT INTO disposition VALUES (?,?,?,?)", (record["decision"], when, state, note),
    )
    return {"decision": record["decision"], "closed": True, "disposition": new}


def inspect(db, data):
    record = read(db, data["decision"])
    return record | {"release_changes": stale_sources(db, record)}


def list_recent(db, data):
    key = identifier(data["key"])
    since = number(data.get("since", 0))
    limit = number(data.get("limit", 20), 1, 100)
    return {"key": key, "decisions": [dict(row) for row in db.execute(
        """SELECT d.decision, d.created, x.state FROM delivered_decision d
           LEFT JOIN disposition x ON d.decision=x.decision
           WHERE d.key=? AND d.created>=? ORDER BY d.created DESC, d.decision DESC LIMIT ?""",
        (key, since, limit),
    )]}


def status_totals(db, data):
    key = identifier(data["key"])
    since = number(data.get("since", 0))
    rows = db.execute(
        """SELECT coalesce(x.state,'open') AS state,count(*) AS total
           FROM delivered_decision d LEFT JOIN disposition x ON d.decision=x.decision
           WHERE d.key=? AND d.created>=? GROUP BY x.state ORDER BY x.state""", (key, since),
    )
    counts = {row["state"]: row["total"] for row in rows}
    return {"key": key, "since": since, "counts": counts, "total": sum(counts.values())}
