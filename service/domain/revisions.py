"""Named immutable snapshots with an independently movable release pointer."""
from dataclasses import dataclass
import re

from ..codec import decode, encode, payload_hash
from ..errors import ServiceError


@dataclass(frozen=True)
class Snapshot:
    namespace: str
    key: str
    revision: int
    generation: int
    fingerprint: str
    content: dict

    def reference(self):
        return {
            "namespace": self.namespace, "key": self.key, "revision": self.revision,
            "generation": self.generation, "fingerprint": self.fingerprint,
        }


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,79}", value):
        raise ValueError("Use a nonempty identifier of at most 80 characters")
    return value


def number(value, minimum=0, maximum=2**53 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"Use an integer from {minimum} to {maximum}")
    return value


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS snapshot (
            namespace TEXT NOT NULL,
            name TEXT NOT NULL,
            revision INTEGER NOT NULL,
            fingerprint TEXT NOT NULL,
            content TEXT NOT NULL,
            PRIMARY KEY(namespace, name, revision),
            UNIQUE(namespace, name, fingerprint)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS release (
            namespace TEXT NOT NULL,
            name TEXT NOT NULL,
            generation INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            reason TEXT NOT NULL,
            PRIMARY KEY(namespace, name, generation),
            FOREIGN KEY(namespace, name, revision) REFERENCES snapshot(namespace, name, revision)
        )
    """)


def active_generation(db, namespace, key):
    return db.execute(
        "SELECT coalesce(max(generation), 0) FROM release WHERE namespace = ? AND name = ?",
        (namespace, identifier(key)),
    ).fetchone()[0]


def stage(db, namespace, key, content):
    identifier(key)
    if not isinstance(content, dict):
        raise ValueError("Snapshot content must be an object")
    digest = payload_hash(content)
    row = db.execute(
        "SELECT revision FROM snapshot WHERE namespace = ? AND name = ? AND fingerprint = ?",
        (namespace, key, digest),
    ).fetchone()
    if row:
        return {"key": key, "revision": row["revision"], "fingerprint": digest, "created": False}
    latest = db.execute(
        "SELECT coalesce(max(revision),0) FROM snapshot WHERE namespace = ? AND name = ?",
        (namespace, key),
    ).fetchone()[0]
    db.execute(
        "INSERT INTO snapshot VALUES (?,?,?,?,?)",
        (namespace, key, latest + 1, digest, encode(content)),
    )
    return {"key": key, "revision": latest + 1, "fingerprint": digest, "created": True}


def load(db, namespace, key, revision=None):
    key = identifier(key)
    if revision is None:
        row = db.execute(
            """SELECT s.*, r.generation FROM release r JOIN snapshot s
                 ON (s.namespace,s.name,s.revision) = (r.namespace,r.name,r.revision)
                 WHERE r.namespace=? AND r.name=? ORDER BY r.generation DESC LIMIT 1""",
            (namespace, key),
        ).fetchone()
    else:
        row = db.execute(
            "SELECT *,0 AS generation FROM snapshot WHERE namespace=? AND name=? AND revision=?",
            (namespace, key, number(revision, 1)),
        ).fetchone()
    if row is None:
        raise ServiceError(404, "snapshot_missing", f"No usable {namespace} snapshot for {key}")
    return Snapshot(namespace, key, row["revision"], row["generation"], row["fingerprint"],
                    decode(row["content"].encode()))


def promote(db, namespace, key, revision, generation, reason):
    target = load(db, namespace, key, revision)
    current = active_generation(db, namespace, key)
    if number(generation) != current:
        raise ServiceError(409, "release_changed", "Reload the release generation before publishing")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 200:
        raise ValueError("Provide a release reason of at most 200 characters")
    if current and load(db, namespace, key).revision == revision:
        return load(db, namespace, key).reference() | {"changed": False}
    db.execute(
        "INSERT INTO release VALUES (?,?,?,?,?)",
        (namespace, key, current + 1, target.revision, reason.strip()),
    )
    return load(db, namespace, key).reference() | {"changed": True}


def history(db, namespace, key, limit=20):
    key = identifier(key)
    return [dict(row) for row in db.execute(
        """SELECT r.generation, r.revision, r.reason, s.fingerprint
             FROM release r JOIN snapshot s
               ON (s.namespace,s.name,s.revision) = (r.namespace,r.name,r.revision)
             WHERE r.namespace=? AND r.name=?
             ORDER BY r.generation DESC LIMIT ?""",
        (namespace, key, number(limit, 1, 100)),
    )]


def changes(db, namespace, key, old, new):
    before = load(db, namespace, key, old).content
    after = load(db, namespace, key, new).content
    return {"added": sorted(after.keys() - before.keys()),
            "removed": sorted(before.keys() - after.keys()),
            "changed": sorted(k for k in before.keys() & after.keys() if before[k] != after[k])}
