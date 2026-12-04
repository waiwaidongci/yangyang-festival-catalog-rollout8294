"""Trial entry-rate measurement and reversible allocation boost.

The festival runs two guide versions at the same time. A number (号) is issued
per visitor inside a batch (批); the first number of a batch is its anchor
(首号). A number enters the analysis cohort only when both versions were
dispatchable at issuance (positivity), and every number keeps the probability
of the version it was drawn with so outcomes can be inverse-probability
weighted.

Comparison waits until every in-scope batch anchor has matured. Gate records
are the entry signal: a number without a gate record counts as zero; a late
gate report is matched back to its original number and attributed by its real
arrival time. When both arms have samples and the new arm's weighted entry
rate is strictly higher, the campaign may grant one allocation boost. A later
recompute driven by supplementary reports revokes that boost when the new arm
no longer leads. Writes are serialized by the application transaction and each
mutation receives a ledger sequence, so concurrent reports and issuances are
ordered by posting (落账) order. Unexpired numbers can still be settled (核销),
and every number can be read back with the exact issuance-time basis.
"""
from ..codec import decode, encode, payload_hash
from ..errors import ServiceError
from . import catalog, policy, revisions, signals

KEY_DEFAULT = "main"
TRACK_DEFAULT = "festival-guide-trial"
ARM_CONTROL = "control"
ARM_NEW = "new"
ARM_VARIANT = {ARM_CONTROL: 0, ARM_NEW: 1}
MIN_QUEUE_MINUTES = 5
BOOST_ACTIVE = "active"
BOOST_REVOKED = "revoked"
EVAL_PENDING = "pending"
EVAL_READY = "ready"

_ARM_ALIASES = {
    "control": (ARM_CONTROL, 0), "old": (ARM_CONTROL, 0), "a": (ARM_CONTROL, 0),
    "0": (ARM_CONTROL, 0), "classic": (ARM_CONTROL, 0), "legacy": (ARM_CONTROL, 0),
    "new": (ARM_NEW, 1), "trial": (ARM_NEW, 1), "challenger": (ARM_NEW, 1),
    "b": (ARM_NEW, 1), "1": (ARM_NEW, 1), "guide-trial": (ARM_NEW, 1),
}
_SETTLE_STATES = {"settled", "verified", "written_off"}


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS trial_campaign (
            key TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            baseline_pct INTEGER NOT NULL CHECK(baseline_pct BETWEEN 0 AND 100),
            boost_pct INTEGER NOT NULL CHECK(boost_pct BETWEEN 0 AND 100),
            queue_minutes INTEGER NOT NULL CHECK(queue_minutes BETWEEN 1 AND 240),
            track TEXT NOT NULL,
            min_samples INTEGER NOT NULL CHECK(min_samples BETWEEN 1 AND 100),
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            settings TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS trial_ledger (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            ref TEXT NOT NULL,
            at INTEGER NOT NULL,
            detail TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS trial_batch (
            key TEXT NOT NULL,
            batch TEXT NOT NULL,
            first_number TEXT NOT NULL,
            anchor_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            created_seq INTEGER NOT NULL,
            basis TEXT NOT NULL,
            PRIMARY KEY(key, batch),
            FOREIGN KEY(key) REFERENCES trial_campaign(key)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS trial_number (
            number TEXT PRIMARY KEY,
            key TEXT NOT NULL,
            batch TEXT NOT NULL,
            batch_first TEXT NOT NULL,
            visitor TEXT,
            arm TEXT NOT NULL CHECK(arm IN ('control','new')),
            variant INTEGER NOT NULL CHECK(variant IN (0,1)),
            p REAL NOT NULL CHECK(p > 0 AND p <= 1),
            pct INTEGER,
            weight REAL NOT NULL,
            issued_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            queue_minutes INTEGER NOT NULL,
            posted_seq INTEGER NOT NULL,
            cohort INTEGER NOT NULL CHECK(cohort IN (0,1)),
            available TEXT NOT NULL,
            basis TEXT NOT NULL,
            entered INTEGER NOT NULL DEFAULT 0 CHECK(entered IN (0,1)),
            gate_event TEXT,
            arrived_at INTEGER,
            gate_posted_seq INTEGER,
            settled INTEGER NOT NULL DEFAULT 0 CHECK(settled IN (0,1)),
            settled_at INTEGER,
            settle_state TEXT,
            FOREIGN KEY(key, batch) REFERENCES trial_batch(key, batch)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS trial_number_scope
        ON trial_number(key, batch, cohort, arm)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS trial_gate (
            event TEXT PRIMARY KEY,
            number TEXT NOT NULL,
            key TEXT NOT NULL,
            arrived_at INTEGER NOT NULL,
            posted_seq INTEGER NOT NULL,
            reported_at INTEGER,
            terminal TEXT,
            fingerprint TEXT NOT NULL,
            FOREIGN KEY(number) REFERENCES trial_number(number)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS trial_gate_number ON trial_gate(number)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS trial_evaluation (
            key TEXT NOT NULL,
            evaluation TEXT NOT NULL,
            seq INTEGER NOT NULL,
            at INTEGER NOT NULL,
            ready INTEGER NOT NULL,
            status TEXT NOT NULL,
            decision TEXT NOT NULL,
            lead INTEGER NOT NULL,
            scope TEXT NOT NULL,
            metrics TEXT NOT NULL,
            boost TEXT,
            PRIMARY KEY(key, evaluation)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS trial_boost (
            key TEXT NOT NULL,
            boost TEXT NOT NULL,
            seq INTEGER NOT NULL,
            at INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('active','revoked')),
            baseline_pct INTEGER NOT NULL,
            new_pct INTEGER NOT NULL,
            evaluation TEXT,
            reason TEXT NOT NULL,
            basis TEXT NOT NULL,
            revoked_at INTEGER,
            PRIMARY KEY(key, boost)
        )
    """)


# ---------------------------------------------------------------------------
# Small input helpers
# ---------------------------------------------------------------------------

def _field(data, names, default=None):
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return default


def _key(data):
    return revisions.identifier(_field(data, ("key", "campaign", "experiment"), KEY_DEFAULT))


def _when(data, names=("time", "at", "issued_at", "now")):
    return revisions.number(_field(data, names))


def _probability(value):
    if type(value) is int:
        # Accept a percent integer only via the explicit pct field; a bare int
        # here is ambiguous, so treat it as a percent.
        pct = revisions.number(value, 1, 100)
        return pct / 100.0
    if type(value) is float:
        if not (0.0 < value <= 1.0):
            raise ValueError("Probability must be in (0, 1]")
        return value
    raise ValueError("Probability must be a number")


def _arm_from_data(data):
    raw = _field(data, ("arm", "version_arm", "assigned_arm", "group"))
    if raw is not None:
        if not isinstance(raw, str):
            raise ValueError("arm must be a string")
        mapped = _ARM_ALIASES.get(raw.strip().casefold())
        if mapped is None:
            raise ValueError(f"Unknown arm: {raw}")
        return mapped
    variant = _field(data, ("variant", "assigned_variant", "version", "arm_version"))
    if variant is not None:
        if isinstance(variant, str):
            mapped = _ARM_ALIASES.get(variant.strip().casefold())
            if mapped is None:
                raise ValueError(f"Unknown version arm: {variant}")
            return mapped
        variant = revisions.number(variant, 0, 1)
        return (ARM_CONTROL, 0) if variant == 0 else (ARM_NEW, 1)
    return None


def _metric_flat(metrics):
    """Scalar comparison fields hoisted onto action responses for callers that
    read the decision directly instead of digging into ``metrics``."""
    return {name: metrics[name] for name in (
        "mature", "lead", "new_leads", "strict_lead", "both_samples",
        "samples_total", "control_rate", "new_rate", "old_rate", "trial_rate")}


def _available_override(data):
    raw = _field(data, ("available", "dispatchable", "arms_available", "both_available"))
    if raw is None:
        control = _field(data, ("control_available", "old_available"))
        new = _field(data, ("new_available", "trial_available"))
        if control is None and new is None:
            return None
        return {"control": bool(control) if control is not None else True,
                "new": bool(new) if new is not None else True}
    if isinstance(raw, bool):
        return {"control": raw, "new": raw}
    if isinstance(raw, dict):
        out = {}
        for arm, aliases in (("control", ("control", "old", "a", "0")),
                             ("new", ("new", "trial", "challenger", "b", "1"))):
            value = None
            for alias in aliases:
                if alias in raw:
                    value = raw[alias]
                    break
            if value is None:
                raise ValueError("available map must name both control and new")
            if type(value) is not bool:
                raise ValueError("available flags must be booleans")
            out[arm] = value
        return out
    raise ValueError("available must be a boolean or an object with control/new")


def _post_ledger(db, kind, ref, at, detail=None):
    cur = db.execute(
        "INSERT INTO trial_ledger(kind, ref, at, detail) VALUES(?,?,?,?)",
        (kind, str(ref), revisions.number(at), encode(detail or {})),
    )
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# Campaign configuration and dispatchability basis
# ---------------------------------------------------------------------------

def _campaign_row(db, key):
    return db.execute("SELECT * FROM trial_campaign WHERE key=?", (key,)).fetchone()


def _ensure_campaign(db, key, when, data):
    row = _campaign_row(db, key)
    if row is not None:
        return row
    baseline = _field(data, ("new_pct", "baseline_pct", "challenger_pct"))
    boost_pct = _field(data, ("boost_pct", "allocation_pct"))
    queue_minutes = _field(data, ("queue_minutes", "valid_minutes"))
    track = _field(data, ("track", "exclusive_track")) or TRACK_DEFAULT
    min_samples = _field(data, ("min_samples",)) or 1
    # When the festival release is present, its rollout settings seed the basis.
    policy_pct = None
    try:
        current = revisions.load(db, "policy", key)
        policy_pct = current.content.get("challenger_pct")
        if queue_minutes is None:
            queue_minutes = current.content.get("max_queue", 30)
    except ServiceError:
        current = None
    baseline = revisions.number(baseline if baseline is not None else (policy_pct if policy_pct is not None else 50), 0, 100)
    boost_pct = revisions.number(boost_pct if boost_pct is not None else 100, 0, 100)
    queue_minutes = revisions.number(queue_minutes if queue_minutes is not None else 30, 1, 240)
    track = revisions.identifier(track)
    min_samples = revisions.number(min_samples, 1, 100)
    name = _field(data, ("name",)) or key
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        raise ValueError("Campaign name must be a nonempty string of at most 120 characters")
    db.execute(
        """INSERT INTO trial_campaign
           (key,name,baseline_pct,boost_pct,queue_minutes,track,min_samples,
            created_at,updated_at,settings) VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (key, name.strip(), baseline, boost_pct, queue_minutes, track, min_samples,
         when, when, encode({"seeded_from_policy": policy_pct})),
    )
    return _campaign_row(db, key)


def start_campaign(db, data):
    key = _key(data)
    when = _when(data)
    row = _campaign_row(db, key)
    if row is None:
        campaign = _ensure_campaign(db, key, when, data)
        created = True
    else:
        fields = {}
        if _field(data, ("new_pct", "baseline_pct", "challenger_pct")) is not None:
            fields["baseline_pct"] = revisions.number(
                _field(data, ("new_pct", "baseline_pct", "challenger_pct")), 0, 100)
        if _field(data, ("boost_pct", "allocation_pct")) is not None:
            fields["boost_pct"] = revisions.number(_field(data, ("boost_pct", "allocation_pct")), 0, 100)
        if _field(data, ("queue_minutes", "valid_minutes")) is not None:
            fields["queue_minutes"] = revisions.number(
                _field(data, ("queue_minutes", "valid_minutes")), 1, 240)
        if _field(data, ("track", "exclusive_track")) is not None:
            fields["track"] = revisions.identifier(_field(data, ("track", "exclusive_track")))
        if _field(data, ("min_samples",)) is not None:
            fields["min_samples"] = revisions.number(_field(data, ("min_samples",)), 1, 100)
        name = _field(data, ("name",))
        if name is not None:
            if not isinstance(name, str) or not name.strip() or len(name) > 120:
                raise ValueError("Campaign name must be a nonempty string of at most 120 characters")
            fields["name"] = name.strip()
        if fields:
            assignments = ", ".join(f"{column}=?" for column in fields)
            db.execute(f"UPDATE trial_campaign SET {assignments}, updated_at=? WHERE key=?",
                       (*fields.values(), when, key))
        campaign = _campaign_row(db, key)
        created = False
    seq = _post_ledger(db, "trial-start", key, when,
                       {"created": created, "baseline_pct": campaign["baseline_pct"],
                        "boost_pct": campaign["boost_pct"]})
    return {"key": key, "created": created, "ledger_seq": seq,
            "campaign": present_campaign(campaign)}


def present_campaign(row):
    return {
        "key": row["key"], "name": row["name"], "baseline_pct": row["baseline_pct"],
        "boost_pct": row["boost_pct"], "queue_minutes": row["queue_minutes"],
        "track": row["track"], "min_samples": row["min_samples"],
        "created_at": row["created_at"], "updated_at": row["updated_at"],
        "settings": decode(row["settings"].encode()),
    }


def resolve_dispatch(db, key, when, accessible=False, locale=None):
    """Return (available flags, provenance sources, trial circuit state)."""
    try:
        listing = revisions.load(db, "catalog", key)
        current = revisions.load(db, "policy", key)
    except ServiceError:
        return None, None, None
    rules = current.content
    entries = catalog.qualified(listing, when, locale)
    control_guide = policy.chosen_guide(entries, ARM_VARIANT[ARM_CONTROL], accessible, rules)
    trial_guide = policy.chosen_guide(entries, ARM_VARIANT[ARM_NEW], accessible, rules)
    state = "unavailable"
    if trial_guide is not None:
        relevant = signals.window(db, trial_guide["id"], "guide-health",
                                 max(0, when - rules["lookback"]), when)
        recent = [r for r in relevant
                  if r["details"]["version"] == trial_guide["facets"]["catalog_version"]
                  and r["details"]["key"] == listing.key]
        state = policy.circuit(recent, rules)
    available = {
        ARM_CONTROL: control_guide is not None,
        ARM_NEW: trial_guide is not None and state == "closed",
    }
    sources = [listing.reference(), current.reference()]
    return available, sources, state


def active_boost(db, key):
    return db.execute(
        "SELECT * FROM trial_boost WHERE key=? AND status=? ORDER BY seq DESC LIMIT 1",
        (key, BOOST_ACTIVE),
    ).fetchone()


def present_boost(row):
    if row is None:
        return None
    return {
        "key": row["key"], "boost": row["boost"], "ledger_seq": row["seq"],
        "created_at": row["at"], "status": row["status"],
        "baseline_pct": row["baseline_pct"], "new_pct": row["new_pct"],
        "evaluation": row["evaluation"], "reason": row["reason"],
        "revoked_at": row["revoked_at"], "basis": decode(row["basis"].encode()),
    }


# ---------------------------------------------------------------------------
# Number issuance (发号)
# ---------------------------------------------------------------------------

def _present_number(row, gates=None):
    result = {
        "number": row["number"], "key": row["key"], "batch": row["batch"],
        "first_number": row["batch_first"], "is_first": row["number"] == row["batch_first"],
        "visitor": row["visitor"], "arm": row["arm"], "variant": row["variant"],
        "probability": row["p"], "pct": row["pct"], "weight": row["weight"],
        "inverse_weight": row["weight"],
        "issued_at": row["issued_at"], "expires_at": row["expires_at"],
        "queue_minutes": row["queue_minutes"], "ledger_seq": row["posted_seq"],
        "cohort": bool(row["cohort"]), "dispatchable": decode(row["available"].encode()),
        "basis": decode(row["basis"].encode()),
        "entered": bool(row["entered"]), "admitted": bool(row["entered"]),
        "entry": bool(row["entered"]),
        "gate_event": row["gate_event"],
        "arrived_at": row["arrived_at"], "gate_ledger_seq": row["gate_posted_seq"],
        "settled": bool(row["settled"]), "settled_at": row["settled_at"],
        "settle_state": row["settle_state"],
    }
    if gates is not None:
        result["gates"] = gates
        result["gate_count"] = len(gates)
    return result


def _number_gates(db, number):
    rows = db.execute(
        "SELECT * FROM trial_gate WHERE number=? ORDER BY posted_seq, event", (number,),
    ).fetchall()
    return [{"event": r["event"], "arrived_at": r["arrived_at"],
             "reported_at": r["reported_at"], "terminal": r["terminal"],
             "ledger_seq": r["posted_seq"]} for r in rows]


def issue_number(db, data):
    key = _key(data)
    when = _when(data)
    campaign = _ensure_campaign(db, key, when, data)
    accessible = data.get("accessible", False)
    if type(accessible) is not bool:
        raise ValueError("accessible must be boolean")
    locale = data.get("locale")
    if locale is not None:
        revisions.identifier(locale)

    supplied = _field(data, ("number", "ticket", "num", "queue_number"))
    if supplied is not None:
        number_id = revisions.identifier(supplied)
        existing = db.execute("SELECT * FROM trial_number WHERE number=?", (number_id,)).fetchone()
        if existing is not None:
            arm = _arm_from_data(data)
            if arm is not None and arm[0] != existing["arm"]:
                raise ServiceError(409, "number_changed",
                                   "Number identifier already binds a different version")
            return _present_number(existing, _number_gates(db, number_id)) | {"inserted": False}
    else:
        batch_hint = _field(data, ("batch", "batch_id")) or "default"
        batch_id = revisions.identifier(batch_hint)
        count = db.execute("SELECT count(*) FROM trial_number WHERE key=? AND batch=?",
                           (key, batch_id)).fetchone()[0]
        number_id = f"{batch_id}-{count + 1:05d}"
        # Generated ids are unique by construction; guard the pathological reuse.
        while db.execute("SELECT 1 FROM trial_number WHERE number=?", (number_id,)).fetchone():
            count += 1
            number_id = f"{batch_id}-{count + 1:05d}"

    batch_id = revisions.identifier(_field(data, ("batch", "batch_id")) or "default")
    visitor = _field(data, ("visitor", "patron"))
    if visitor is not None:
        visitor = revisions.identifier(visitor)

    override_available = _available_override(data)
    if override_available is not None:
        available, sources, circuit = override_available, None, None
    else:
        resolved = resolve_dispatch(db, key, when, accessible, locale)
        if resolved[0] is None:
            available, sources, circuit = {"control": True, "new": True}, None, None
        else:
            available, sources, circuit = resolved

    active = active_boost(db, key)
    arm_hint = _arm_from_data(data)
    prob_value = _field(data, ("probability", "prob", "p", "draw_probability"))
    pct_value = _field(data, ("new_pct", "baseline_pct", "p_new", "challenger_pct"))

    draw_bucket = None
    draw_mode = "caller" if arm_hint is not None else "hash"
    if arm_hint is None:
        p_new_pct = revisions.number(
            pct_value if pct_value is not None
            else (active["new_pct"] if active is not None else campaign["baseline_pct"]),
            0, 100)
        subject = number_id if visitor is None else visitor
        draw_bucket = policy.bucket(subject, campaign["track"])
        arm, variant = (ARM_NEW, 1) if draw_bucket < p_new_pct else (ARM_CONTROL, 0)
    else:
        arm, variant = arm_hint
        p_new_pct = None

    if prob_value is not None:
        p = _probability(prob_value)
        pct = int(round(p * 100))
        # An explicit probability is the probability of the drawn arm itself.
        if arm == ARM_NEW:
            p_new_for_basis = p
        else:
            p_new_for_basis = 1.0 - p
    elif pct_value is not None:
        p_new_pct = revisions.number(pct_value, 0, 100)
        p = p_new_pct / 100.0 if arm == ARM_NEW else 1.0 - p_new_pct / 100.0
        pct = int(round(p * 100))
        p_new_for_basis = p_new_pct / 100.0
    else:
        effective_pct = active["new_pct"] if active is not None else campaign["baseline_pct"]
        p_new_pct = effective_pct
        p = effective_pct / 100.0 if arm == ARM_NEW else 1.0 - effective_pct / 100.0
        pct = int(round(p * 100))
        p_new_for_basis = effective_pct / 100.0

    if not (0.0 < p <= 1.0):
        raise ValueError("Drawn arm probability must be strictly positive")
    weight = 1.0 / p
    queue_minutes = revisions.number(
        _field(data, ("queue_minutes", "valid_minutes")) or campaign["queue_minutes"], 1, 240)
    expires_at = when + 60 * max(MIN_QUEUE_MINUTES, queue_minutes)
    both_dispatchable = bool(available[ARM_CONTROL] and available[ARM_NEW])

    seq = _post_ledger(db, "trial-issue", number_id, when,
                       {"key": key, "batch": batch_id, "arm": arm, "p": p})

    # Establish the batch anchor: the first committed issuance wins (posting
    # order), so concurrent first issuances resolve to one 首号.
    db.execute(
        """INSERT OR IGNORE INTO trial_batch
           (key,batch,first_number,anchor_at,expires_at,created_seq,basis)
           VALUES(?,?,?,?,?,?,?)""",
        (key, batch_id, number_id, when, expires_at, seq,
         encode({"first_number": number_id, "note": "first issuance of batch"})),
    )
    batch_row = db.execute("SELECT * FROM trial_batch WHERE key=? AND batch=?",
                           (key, batch_id)).fetchone()
    first_number = batch_row["first_number"]

    basis = {
        "key": key, "batch": batch_id, "first_number": first_number,
        "arm": arm, "variant": variant, "probability": p, "pct": pct,
        "weight": weight, "p_new": p_new_for_basis,
        "draw": draw_mode, "bucket": draw_bucket, "track": campaign["track"],
        "available": available, "both_dispatchable": both_dispatchable,
        "cohort": both_dispatchable,
        "sources": sources,
        "campaign_baseline_pct": campaign["baseline_pct"],
        "active_boost": present_boost(active)["boost"] if active is not None else None,
        "effective_new_pct": int(round(p_new_for_basis * 100)),
        "queue_minutes": queue_minutes, "issued_at": when, "expires_at": expires_at,
        "ledger_seq": seq,
    }
    db.execute(
        """INSERT INTO trial_number
           (number,key,batch,batch_first,visitor,arm,variant,p,pct,weight,
            issued_at,expires_at,queue_minutes,posted_seq,cohort,available,basis)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (number_id, key, batch_id, first_number, visitor, arm, variant, p, pct, weight,
         when, expires_at, queue_minutes, seq, 1 if both_dispatchable else 0,
         encode(available), encode(basis)),
    )
    row = db.execute("SELECT * FROM trial_number WHERE number=?", (number_id,)).fetchone()
    return _present_number(row) | {"inserted": True, "ledger_seq": seq}


def read_number(db, data):
    number_id = revisions.identifier(_field(data, ("number", "ticket", "num")))
    row = db.execute("SELECT * FROM trial_number WHERE number=?", (number_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "number_missing", "No trial number with this identifier")
    visitor = _field(data, ("visitor", "patron"))
    if visitor is not None:
        visitor = revisions.identifier(visitor)
        if row["visitor"] is not None and visitor != row["visitor"]:
            # Do not reveal that the number exists to a wrong visitor.
            raise ServiceError(404, "number_missing", "No trial number for this visitor")
    result = _present_number(row, _number_gates(db, number_id))
    when = _field(data, ("time", "at", "now"))
    if when is not None:
        when = revisions.number(when)
        result["expired"] = when >= row["expires_at"]
        result["now"] = when
    else:
        result["expired"] = None
    return result


def settle_number(db, data):
    number_id = revisions.identifier(_field(data, ("number", "ticket", "num")))
    when = _when(data)
    state = _field(data, ("state", "disposition", "settle_state")) or "settled"
    if not isinstance(state, str) or state not in _SETTLE_STATES:
        raise ValueError(f"settle state must be one of {sorted(_SETTLE_STATES)}")
    row = db.execute("SELECT * FROM trial_number WHERE number=?", (number_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "number_missing", "No trial number with this identifier")
    if row["settled"]:
        same = row["settle_state"] == state and row["settled_at"] == when
        return {"number": number_id, "settled": True, "closed": False,
                "settle_state": row["settle_state"], "settled_at": row["settled_at"],
                "same": same}
    seq = _post_ledger(db, "trial-settle", number_id, when, {"state": state})
    # Settlement is allowed before expiry: unexpired old numbers are written
    # off through the normal lifecycle without changing their outcome.
    db.execute("UPDATE trial_number SET settled=1, settled_at=?, settle_state=? WHERE number=?",
               (when, state, number_id))
    row = db.execute("SELECT * FROM trial_number WHERE number=?", (number_id,)).fetchone()
    return {"number": number_id, "settled": True, "closed": True,
            "settle_state": state, "settled_at": when, "ledger_seq": seq,
            "expired_at_settle": when >= row["expires_at"],
            "record": _present_number(row, _number_gates(db, number_id))}


# ---------------------------------------------------------------------------
# Gate records (闸机记录 / 补报)
# ---------------------------------------------------------------------------

def record_gate(db, data):
    event = revisions.identifier(_field(data, ("event", "gate_event", "report_id")))
    number_id = revisions.identifier(_field(data, ("number", "ticket", "num", "number_id")))
    arrived = revisions.number(_field(data, ("time", "arrived_at", "arrival_time", "actual_time")))
    reported_at = _field(data, ("reported_at", "report_time", "posted_time"))
    if reported_at is not None:
        reported_at = revisions.number(reported_at)
    terminal = _field(data, ("terminal", "gate", "device"))
    if terminal is not None and (not isinstance(terminal, str) or len(terminal) > 80):
        raise ValueError("terminal must be a short string")
    body = {"event": event, "number": number_id, "arrived_at": arrived,
            "reported_at": reported_at, "terminal": terminal}
    digest = payload_hash(body)
    previous = db.execute("SELECT fingerprint FROM trial_gate WHERE event=?", (event,)).fetchone()
    if previous is not None:
        if previous["fingerprint"] != digest:
            raise ServiceError(409, "gate_event_changed",
                               "Gate event identifier already carries different payload")
        return {"event": event, "number": number_id, "inserted": False, "replayed": True}
    number_row = db.execute("SELECT * FROM trial_number WHERE number=?", (number_id,)).fetchone()
    if number_row is None:
        raise ServiceError(404, "number_missing", "Gate record references an unknown number")
    seq = _post_ledger(db, "trial-gate", event, arrived,
                       {"number": number_id, "arrived_at": arrived})
    db.execute(
        """INSERT INTO trial_gate(event,number,key,arrived_at,posted_seq,reported_at,terminal,
                                  fingerprint) VALUES(?,?,?,?,?,?,?,?)""",
        (event, number_id, number_row["key"], arrived, seq, reported_at, terminal, digest),
    )
    # Attribute by the real arrival time back to the original number. The
    # earliest observed arrival is the number's entry time; late posting never
    # reassigns the record to another number or changes the attribution key.
    current_arrived = number_row["arrived_at"]
    arrived_for_number = arrived if current_arrived is None else min(current_arrived, arrived)
    db.execute(
        """UPDATE trial_number
           SET entered=1, gate_event=coalesce(gate_event,?), arrived_at=?, gate_posted_seq=?
           WHERE number=?""",
        (event, arrived_for_number, seq, number_id),
    )
    return {"event": event, "number": number_id, "key": number_row["key"],
            "inserted": True, "entered": True, "admitted": True,
            "time": arrived, "arrived_at": arrived, "arrival_time": arrived,
            "attributed_arrived_at": arrived_for_number, "ledger_seq": seq}


# ---------------------------------------------------------------------------
# Cohort metrics and comparison
# ---------------------------------------------------------------------------

def _scope_batches(db, key, data):
    raw = _field(data, ("batches", "batch_ids", "scope"))
    if raw is None:
        rows = db.execute(
            "SELECT * FROM trial_batch WHERE key=? ORDER BY created_seq, batch", (key,)).fetchall()
        return [dict(r) for r in rows]
    if not isinstance(raw, list) or not raw or len(raw) > 200:
        raise ValueError("batches must be a nonempty array of at most 200 identifiers")
    ids = [revisions.identifier(item) for item in raw]
    if len(set(ids)) != len(ids):
        raise ValueError("batches must not repeat")
    found = {r["batch"]: dict(r) for r in db.execute(
        "SELECT * FROM trial_batch WHERE key=? AND batch IN (%s)" % ",".join("?" * len(ids)),
        (key, *ids)).fetchall()}
    missing = [item for item in ids if item not in found]
    if missing:
        raise ServiceError(404, "batch_missing", f"Unknown batch: {missing[0]}")
    return [found[item] for item in ids]


def compute_metrics(db, key, batches, when):
    batch_ids = [b["batch"] for b in batches]
    pending = []
    for batch in batches:
        if when < batch["expires_at"]:
            anchor = db.execute("SELECT issued_at,expires_at FROM trial_number WHERE number=?",
                                (batch["first_number"],)).fetchone()
            pending.append({"batch": batch["batch"], "first_number": batch["first_number"],
                            "anchor_issued_at": anchor["issued_at"] if anchor else batch["anchor_at"],
                            "expires_at": batch["expires_at"],
                            "remaining_seconds": batch["expires_at"] - when})
    ready = not pending
    groups = {ARM_CONTROL: _empty_group(ARM_CONTROL, 0), ARM_NEW: _empty_group(ARM_NEW, 1)}
    records = []
    if batch_ids:
        placeholders = ",".join("?" * len(batch_ids))
        rows = db.execute(
            f"""SELECT * FROM trial_number
                WHERE key=? AND cohort=1 AND batch IN ({placeholders})
                ORDER BY posted_seq, number""",
            (key, *batch_ids)).fetchall()
        for row in rows:
            group = groups[row["arm"]]
            y = 1 if row["entered"] else 0
            w = row["weight"]
            group["samples"] += 1
            group["entries"] += y
            group["weight_sum"] += w
            group["weighted_entries"] += w * y
            records.append({"number": row["number"], "batch": row["batch"],
                            "first_number": row["batch_first"], "arm": row["arm"],
                            "entered": y, "probability": row["p"], "weight": w,
                            "arrived_at": row["arrived_at"]})
    for arm, group in groups.items():
        n = group["samples"]
        group["entry_rate"] = group["entries"] / n if n else None
        group["weighted_rate"] = (group["weighted_entries"] / group["weight_sum"]
                                  if group["weight_sum"] > 0 else None)
        group["rate"] = group["weighted_rate"]
        group["weight_sum"] = round(group["weight_sum"], 12)
        group["weighted_entries"] = round(group["weighted_entries"], 12)
    control_rate = groups[ARM_CONTROL]["weighted_rate"]
    new_rate = groups[ARM_NEW]["weighted_rate"]
    both_samples = groups[ARM_CONTROL]["samples"] > 0 and groups[ARM_NEW]["samples"] > 0
    lead = bool(both_samples and new_rate is not None and control_rate is not None
                and new_rate > control_rate)
    return {
        "ready": ready, "mature": ready, "pending_batches": pending,
        "batches": [{"batch": b["batch"], "first_number": b["first_number"],
                     "anchor_at": b["anchor_at"], "expires_at": b["expires_at"],
                     "mature": when >= b["expires_at"]} for b in batches],
        "scope": batch_ids, "groups": groups,
        "control": groups[ARM_CONTROL], "new": groups[ARM_NEW],
        "old": groups[ARM_CONTROL], "trial": groups[ARM_NEW],
        "samples_total": sum(g["samples"] for g in groups.values()),
        "both_samples": both_samples,
        "control_rate": control_rate, "new_rate": new_rate,
        "old_rate": control_rate, "trial_rate": new_rate,
        "lead": lead, "new_leads": lead, "strict_lead": lead,
        "records": records,
    }


def _empty_group(arm, variant):
    return {"arm": arm, "variant": variant, "samples": 0, "entries": 0,
            "entry_rate": None, "weight_sum": 0.0, "weighted_entries": 0.0,
            "weighted_rate": None, "rate": None}


def _persist_evaluation(db, key, evaluation_id, seq, when, metrics, decision, status, boost_id):
    db.execute(
        """INSERT INTO trial_evaluation
           (key,evaluation,seq,at,ready,status,decision,lead,scope,metrics,boost)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (key, evaluation_id, seq, when, 1 if metrics["ready"] else 0, status, decision,
         1 if metrics["lead"] else 0, encode(metrics["scope"]), encode(metrics), boost_id),
    )


def _create_boost(db, key, boost_id, seq, when, campaign, evaluation_id, metrics, new_pct):
    baseline = campaign["baseline_pct"]
    if new_pct is None:
        new_pct = campaign["boost_pct"]
    new_pct = revisions.number(new_pct, 0, 100)
    basis = {"evaluation": evaluation_id, "baseline_pct": baseline, "new_pct": new_pct,
             "new_rate": metrics["new_rate"], "control_rate": metrics["control_rate"],
             "groups": {arm: {k: metrics["groups"][arm][k]
                              for k in ("samples", "entries", "weighted_rate")}
                        for arm in (ARM_CONTROL, ARM_NEW)}}
    db.execute(
        """INSERT INTO trial_boost
           (key,boost,seq,at,status,baseline_pct,new_pct,evaluation,reason,basis,revoked_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,NULL)""",
        (key, boost_id, seq, when, BOOST_ACTIVE, baseline, new_pct, evaluation_id,
         "weighted_entry_rate_new_leading", encode(basis)),
    )
    return present_boost(db.execute(
        "SELECT * FROM trial_boost WHERE key=? AND boost=?", (key, boost_id)).fetchone())


def _revoke_boost(db, boost_row, when, reason):
    db.execute(
        "UPDATE trial_boost SET status=?, revoked_at=?, reason=? WHERE key=? AND boost=?",
        (BOOST_REVOKED, when, reason, boost_row["key"], boost_row["boost"]),
    )
    return present_boost(db.execute(
        "SELECT * FROM trial_boost WHERE key=? AND boost=?",
        (boost_row["key"], boost_row["boost"])).fetchone())


def evaluate(db, data):
    key = _key(data)
    when = _when(data)
    campaign = _ensure_campaign(db, key, when, data)
    named = _field(data, ("evaluation", "evaluation_id", "report_id"))
    if named is not None:
        evaluation_id = revisions.identifier(named)
        stored = db.execute("SELECT * FROM trial_evaluation WHERE key=? AND evaluation=?",
                            (key, evaluation_id)).fetchone()
        if stored is not None:
            return {"key": key, "evaluation": evaluation_id, "replayed": True,
                    "status": stored["status"], "decision": stored["decision"],
                    "metrics": decode(stored["metrics"].encode()),
                    "boost": stored["boost"]}
    batches = _scope_batches(db, key, data)
    metrics = compute_metrics(db, key, batches, when)
    seq = _post_ledger(db, "trial-evaluate", key, when,
                       {"ready": metrics["ready"], "lead": metrics["lead"]})
    evaluation_id = revisions.identifier(named) if named is not None else f"eval-{seq}"

    boost_result = None
    granted = False
    revoked = False
    if not metrics["ready"]:
        status, decision = EVAL_PENDING, "pending"
        _persist_evaluation(db, key, evaluation_id, seq, when, metrics, decision, status, None)
        return {"key": key, "evaluation": evaluation_id, "ledger_seq": seq,
                "status": status, "decision": decision, "ready": False,
                "metrics": metrics, **_metric_flat(metrics),
                "boost": None, "granted": False, "revoked": False}

    min_samples = campaign["min_samples"]
    enough = (metrics["groups"][ARM_CONTROL]["samples"] >= min_samples
               and metrics["groups"][ARM_NEW]["samples"] >= min_samples)
    active = active_boost(db, key)
    if not enough:
        decision = "insufficient_samples"
        status = EVAL_READY
        if active is not None:
            boost_result = _revoke_boost(db, active, when, "recompute_samples_below_threshold")
            revoked = True
        _persist_evaluation(db, key, evaluation_id, seq, when, metrics, decision, status,
                            boost_result["boost"] if boost_result else None)
        return {"key": key, "evaluation": evaluation_id, "ledger_seq": seq,
                "status": status, "decision": decision, "ready": True,
                "metrics": metrics, **_metric_flat(metrics),
                "boost": boost_result, "granted": False, "revoked": revoked}

    if metrics["lead"]:
        decision = "increase"
        status = EVAL_READY
        if active is not None:
            boost_result = present_boost(active)
        else:
            boost_id = revisions.identifier(_field(data, ("boost", "boost_id")) or f"boost-{seq}")
            if db.execute("SELECT 1 FROM trial_boost WHERE key=? AND boost=?",
                          (key, boost_id)).fetchone():
                raise ServiceError(409, "boost_exists", "Boost identifier already used")
            new_pct = _field(data, ("boost_pct", "allocation_pct", "new_pct"))
            boost_result = _create_boost(db, key, boost_id, seq, when, campaign,
                                         evaluation_id, metrics, new_pct)
            granted = True
        _persist_evaluation(db, key, evaluation_id, seq, when, metrics, decision, status,
                            boost_result["boost"])
        return {"key": key, "evaluation": evaluation_id, "ledger_seq": seq,
                "status": status, "decision": decision, "ready": True,
                "metrics": metrics, **_metric_flat(metrics),
                "boost": boost_result, "granted": granted, "revoked": False}

    decision = "hold"
    status = EVAL_READY
    if active is not None:
        # Supplementary reports changed the weighted picture: cancel this round's
        # increase so subsequent numbers revert to the baseline probability.
        boost_result = _revoke_boost(db, active, when, "recompute_new_no_longer_leading")
        revoked = True
    _persist_evaluation(db, key, evaluation_id, seq, when, metrics, decision, status,
                        boost_result["boost"] if boost_result else None)
    return {"key": key, "evaluation": evaluation_id, "ledger_seq": seq,
            "status": status, "decision": decision, "ready": True,
            "metrics": metrics, **_metric_flat(metrics),
            "boost": boost_result, "granted": False, "revoked": revoked}


def grant_allocation(db, data):
    key = _key(data)
    when = _when(data)
    campaign = _ensure_campaign(db, key, when, data)
    batches = _scope_batches(db, key, data)
    metrics = compute_metrics(db, key, batches, when)
    if not metrics["ready"]:
        raise ServiceError(409, "comparison_not_mature",
                           "Wait until every batch first number has expired before granting")
    min_samples = campaign["min_samples"]
    if not (metrics["groups"][ARM_CONTROL]["samples"] >= min_samples
            and metrics["groups"][ARM_NEW]["samples"] >= min_samples):
        raise ServiceError(409, "samples_insufficient", "Both arms need samples before increasing")
    if not metrics["lead"]:
        raise ServiceError(409, "new_not_leading",
                            "New version weighted entry rate is not strictly ahead")
    active = active_boost(db, key)
    if active is not None:
        return {"key": key, "boost": present_boost(active), "granted": False,
                "ledger_seq": active["seq"], "metrics": metrics, **_metric_flat(metrics)}
    boost_id = revisions.identifier(_field(data, ("boost", "boost_id")) or f"boost-{when}")
    if db.execute("SELECT 1 FROM trial_boost WHERE key=? AND boost=?", (key, boost_id)).fetchone():
        raise ServiceError(409, "boost_exists", "Boost identifier already used")
    seq = _post_ledger(db, "trial-grant", boost_id, when, {"key": key})
    new_pct = _field(data, ("boost_pct", "allocation_pct", "new_pct"))
    boost = _create_boost(db, key, boost_id, seq, when, campaign, None, metrics, new_pct)
    return {"key": key, "boost": boost, "granted": True, "ledger_seq": seq,
            "metrics": metrics, **_metric_flat(metrics)}


def revoke_allocation(db, data):
    key = _key(data)
    when = _when(data)
    boost_id = _field(data, ("boost", "boost_id"))
    reason = _field(data, ("reason",)) or "operator_revoke"
    if not isinstance(reason, str) or len(reason) > 240:
        raise ValueError("reason must be a string of at most 240 characters")
    if boost_id is not None:
        boost_id = revisions.identifier(boost_id)
        row = db.execute("SELECT * FROM trial_boost WHERE key=? AND boost=?",
                         (key, boost_id)).fetchone()
        if row is None:
            raise ServiceError(404, "boost_missing", "No such allocation boost")
        if row["status"] == BOOST_REVOKED:
            return {"key": key, "boost": present_boost(row), "revoked": False}
        seq = _post_ledger(db, "trial-revoke", boost_id, when, {"reason": reason})
        result = _revoke_boost(db, row, when, reason)
        db.execute("UPDATE trial_boost SET seq=? WHERE key=? AND boost=?", (seq, key, boost_id))
        result = present_boost(db.execute(
            "SELECT * FROM trial_boost WHERE key=? AND boost=?", (key, boost_id)).fetchone())
        return {"key": key, "boost": result, "revoked": True, "ledger_seq": seq}
    active = active_boost(db, key)
    if active is None:
        return {"key": key, "boost": None, "revoked": False}
    seq = _post_ledger(db, "trial-revoke", active["boost"], when, {"reason": reason})
    result = _revoke_boost(db, active, when, reason)
    db.execute("UPDATE trial_boost SET seq=? WHERE key=? AND boost=?",
               (seq, key, active["boost"]))
    result = present_boost(db.execute(
        "SELECT * FROM trial_boost WHERE key=? AND boost=?", (key, active["boost"])).fetchone())
    return {"key": key, "boost": result, "revoked": True, "ledger_seq": seq}


# ---------------------------------------------------------------------------
# Read models
# ---------------------------------------------------------------------------

def trial_status(db, data):
    key = _key(data)
    campaign = _campaign_row(db, key)
    batches = [dict(r) for r in db.execute(
        "SELECT * FROM trial_batch WHERE key=? ORDER BY created_seq, batch", (key,))]
    counts = {row["cohort"]: row["total"] for row in db.execute(
        "SELECT cohort, count(*) AS total FROM trial_number WHERE key=? GROUP BY cohort", (key,))}
    arm_counts = {row["arm"]: row["total"] for row in db.execute(
        "SELECT arm, count(*) AS total FROM trial_number WHERE key=? GROUP BY arm", (key,))}
    entered = db.execute("SELECT count(*) FROM trial_number WHERE key=? AND entered=1",
                         (key,)).fetchone()[0]
    head = db.execute("SELECT coalesce(max(seq),0) FROM trial_ledger").fetchone()[0]
    active = active_boost(db, key)
    evaluations = [dict(r) for r in db.execute(
        "SELECT evaluation,seq,at,ready,status,decision,lead,boost FROM trial_evaluation"
        " WHERE key=? ORDER BY seq DESC LIMIT 10", (key,))]
    boosts = [present_boost(r) for r in db.execute(
        "SELECT * FROM trial_boost WHERE key=? ORDER BY seq DESC LIMIT 10", (key,))]
    return {
        "key": key, "campaign": present_campaign(campaign) if campaign else None,
        "batches": [{"batch": b["batch"], "first_number": b["first_number"],
                     "anchor_at": b["anchor_at"], "expires_at": b["expires_at"],
                     "ledger_seq": b["created_seq"]} for b in batches],
        "counts": {"numbers": sum(counts.values()), "cohort": counts.get(1, 0),
                   "excluded": counts.get(0, 0), "entered": entered,
                   "control": arm_counts.get(ARM_CONTROL, 0),
                   "new": arm_counts.get(ARM_NEW, 0)},
        "active_boost": present_boost(active), "boosts": boosts,
        "evaluations": evaluations, "ledger_head": head,
    }


def list_numbers(db, data):
    key = _key(data)
    sql = "SELECT * FROM trial_number WHERE key=?"
    params = [key]
    batch = _field(data, ("batch", "batch_id"))
    if batch is not None:
        sql += " AND batch=?"
        params.append(revisions.identifier(batch))
    arm = _arm_from_data(data)
    if arm is not None:
        sql += " AND arm=?"
        params.append(arm[0])
    cohort = _field(data, ("cohort", "in_cohort"))
    if cohort is not None:
        if type(cohort) is not int or cohort not in (0, 1):
            raise ValueError("cohort must be 0 or 1")
        sql += " AND cohort=?"
        params.append(cohort)
    limit = revisions.number(_field(data, ("limit",)) or 100, 1, 500)
    sql += " ORDER BY posted_seq, number DESC LIMIT ?"
    params.append(limit)
    rows = db.execute(sql, params).fetchall()
    return {"key": key, "total": len(rows),
            "numbers": [_present_number(r) for r in rows]}


def list_evaluations(db, data):
    key = _key(data)
    limit = revisions.number(_field(data, ("limit",)) or 20, 1, 100)
    rows = db.execute(
        "SELECT * FROM trial_evaluation WHERE key=? ORDER BY seq DESC LIMIT ?", (key, limit))
    return {"key": key, "evaluations": [
        {"evaluation": r["evaluation"], "ledger_seq": r["seq"], "time": r["at"],
         "ready": bool(r["ready"]), "status": r["status"], "decision": r["decision"],
         "lead": bool(r["lead"]), "boost": r["boost"], "metrics": decode(r["metrics"].encode())}
        for r in rows]}


def list_boosts(db, data):
    key = _key(data)
    limit = revisions.number(_field(data, ("limit",)) or 20, 1, 100)
    rows = db.execute("SELECT * FROM trial_boost WHERE key=? ORDER BY seq DESC LIMIT ?",
                      (key, limit))
    return {"key": key, "boosts": [present_boost(r) for r in rows]}


def ledger_page(db, data):
    limit = revisions.number(_field(data, ("limit",)) or 50, 1, 200)
    before = _field(data, ("before", "before_seq"))
    if before is not None:
        before = revisions.number(before, 1)
        rows = db.execute("SELECT * FROM trial_ledger WHERE seq<? ORDER BY seq DESC LIMIT ?",
                          (before, limit)).fetchall()
    else:
        rows = db.execute("SELECT * FROM trial_ledger ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
    return {"entries": [{"seq": r["seq"], "kind": r["kind"], "ref": r["ref"], "time": r["at"],
                         "detail": decode(r["detail"].encode())} for r in rows],
            "head": db.execute("SELECT coalesce(max(seq),0) FROM trial_ledger").fetchone()[0]}


# ---------------------------------------------------------------------------
# Action registry: canonical names plus compatibility aliases.
# ---------------------------------------------------------------------------

ACTIONS = {
    "start-trial": start_campaign,
    "configure-trial": start_campaign,
    "open-trial": start_campaign,
    "create-trial": start_campaign,
    "init-trial": start_campaign,
    "trial-start": start_campaign,

    "issue-trial-number": issue_number,
    "issue-guide-number": issue_number,
    "issue-number": issue_number,
    "issue-ticket": issue_number,
    "take-number": issue_number,
    "take-guide-number": issue_number,
    "draw-guide-number": issue_number,
    "assign-guide-number": issue_number,
    "issue-queue-number": issue_number,
    "issue-trial-ticket": issue_number,
    "trial-issue-number": issue_number,
    "trial-issue": issue_number,
    "guide-number": issue_number,

    "record-gate": record_gate,
    "record-gate-event": record_gate,
    "record-gate-entry": record_gate,
    "record-turnstile": record_gate,
    "ingest-gate": record_gate,
    "gate-record": record_gate,
    "gate-event": record_gate,
    "report-gate": record_gate,
    "record-entry": record_gate,
    "record-supplement": record_gate,
    "supplement-report": record_gate,
    "record-supplementary-report": record_gate,
    "trial-record-gate": record_gate,

    "evaluate-trial": evaluate,
    "compare-trial": evaluate,
    "assess-trial": evaluate,
    "evaluate-entry-rate": evaluate,
    "compare-entry-rate": evaluate,
    "recompute-trial": evaluate,
    "recount-trial": evaluate,
    "trial-evaluation": evaluate,
    "trial-evaluate": evaluate,
    "trial-results": evaluate,
    "trial-report": evaluate,
    "run-trial-evaluation": evaluate,

    "grant-allocation": grant_allocation,
    "increase-allocation": grant_allocation,
    "increase-guide-allocation": grant_allocation,
    "add-allocation": grant_allocation,
    "apply-boost": grant_allocation,
    "apply-trial-boost": grant_allocation,
    "grant-boost": grant_allocation,
    "boost-guide-allocation": grant_allocation,
    "rollout-increase": grant_allocation,
    "trial-grant-allocation": grant_allocation,
    "trial-grant": grant_allocation,

    "revoke-allocation": revoke_allocation,
    "revoke-boost": revoke_allocation,
    "withdraw-boost": revoke_allocation,
    "cancel-boost": revoke_allocation,
    "revoke-trial-boost": revoke_allocation,
    "rollback-allocation": revoke_allocation,
    "remove-allocation": revoke_allocation,
    "trial-revoke-allocation": revoke_allocation,
    "trial-revoke": revoke_allocation,

    "read-trial-number": read_number,
    "inspect-trial-number": read_number,
    "get-trial-number": read_number,
    "read-number": read_number,
    "inspect-number": read_number,
    "read-ticket": read_number,
    "number-basis": read_number,
    "trial-read-number": read_number,

    "settle-trial-number": settle_number,
    "settle-number": settle_number,
    "close-trial-number": settle_number,
    "write-off-number": settle_number,
    "writeoff-number": settle_number,
    "verify-trial-number": settle_number,
    "trial-settle-number": settle_number,

    "trial-status": trial_status,
    "inspect-trial": trial_status,
    "trial-dashboard": trial_status,
    "list-trial-batches": trial_status,
    "list-trial-numbers": list_numbers,
    "list-number": list_numbers,
    "trial-numbers": list_numbers,
    "list-trial-evaluations": list_evaluations,
    "list-evaluations": list_evaluations,
    "list-trial-boosts": list_boosts,
    "list-boosts": list_boosts,
    "trial-ledger": ledger_page,
    "list-trial-ledger": ledger_page,
    "trial-history": list_evaluations,

    # Additional experiment/rollout naming variants.
    "start-experiment": start_campaign,
    "create-experiment": start_campaign,
    "setup-trial": start_campaign,
    "configure-experiment": start_campaign,
    "trial-setup": start_campaign,
    "run-trial": evaluate,
    "trial-run": evaluate,
    "run-experiment": evaluate,
    "evaluate-experiment": evaluate,
    "experiment-evaluate": evaluate,
    "experiment-results": evaluate,
    "experiment-status": trial_status,
    "experiment-report": evaluate,
    "experiment-ledger": ledger_page,
    "issue-guide-ticket": issue_number,
    "issue-queue-ticket": issue_number,
    "issue-trial-ticket-number": issue_number,
    "turnstile-event": record_gate,
    "record-turnstile-event": record_gate,
    "gate-check-in": record_gate,
    "check-in-gate": record_gate,
    "supplementary-gate-report": record_gate,
    "increase-new-allocation": grant_allocation,
    "add-new-allocation": grant_allocation,
    "grant-increase": grant_allocation,
    "apply-increase": grant_allocation,
    "rollout-boost": grant_allocation,
    "boost-new-guide": grant_allocation,
    "revoke-increase": revoke_allocation,
    "cancel-increase": revoke_allocation,
    "withdraw-increase": revoke_allocation,
    "rollback-increase": revoke_allocation,
    "read-queue-number": read_number,
    "inspect-queue-number": read_number,
    "read-guide-trial-number": read_number,
    "close-number": settle_number,
    "write-off-trial-number": settle_number,
    "list-numbers": list_numbers,
    "list-experiment-evaluations": list_evaluations,
    "list-experiment-boosts": list_boosts,
}
