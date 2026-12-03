"""Deterministic festival guide routing with circuit isolation and queue continuity."""
from hashlib import blake2s

from ..errors import ServiceError
from . import catalog, decisions, revisions, signals

ACTION = "route-guide"
OBSERVATIONS = {"guide-health"}
DISPOSITIONS = {"admitted", "abandoned"}


def candidate(data):
    result = catalog.require_features(data, {"catalog_version": (1, 9999), "variant": (0, 1),
                                              "accessible": (0, 1), "queue_minutes": (0, 240)})
    return result


def validate(data):
    keys = {"challenger_pct", "health_floor", "trip_errors", "lookback", "readmit_good",
            "max_queue", "exclusive_track"}
    if not isinstance(data, dict) or set(data) != keys:
        raise ValueError("Unexpected or missing rollout settings")
    output = dict(data)
    for name, bounds in {"challenger_pct": (0, 100), "health_floor": (1, 50),
                         "trip_errors": (1, 50), "lookback": (1, 86400),
                         "readmit_good": (1, 50), "max_queue": (1, 240)}.items():
        output[name] = revisions.number(data[name], *bounds)
    output["exclusive_track"] = revisions.identifier(data["exclusive_track"])
    if output["trip_errors"] > output["health_floor"]:
        raise ValueError("Trip threshold cannot exceed the supported health sample")
    return output


def bucket(visitor, track):
    body = f"{len(visitor)}:{visitor}{track}".encode()
    return int.from_bytes(blake2s(body, digest_size=8).digest(), "big") % 100


def circuit(samples, settings):
    if len(samples) < settings["health_floor"]:
        return "warming"
    opened = False
    bad = 0
    recovery = 0
    for row in reversed(samples):
        if row["value"] == 0:
            bad += 1
            recovery = 0
            if bad >= settings["trip_errors"]:
                opened = True
        else:
            recovery += 1
            if recovery >= settings["readmit_good"]:
                bad = 0
                opened = False
    return "open" if opened else "closed"


def check_signal(db, data):
    row = signals.Observation.parse(data)
    if row.kind != "guide-health" or row.value not in (0, 1):
        raise ValueError("Guide health values use 0 (failed) and 1 (passed)")
    listing = revisions.load(db, "catalog", row.details["key"])
    if row.subject not in listing.content["candidates"]:
        raise ServiceError(404, "guide_missing", "Health event references an unknown guide")
    variant = listing.content["candidates"][row.subject]
    if row.details["version"] != variant["facets"]["catalog_version"]:
        raise ServiceError(409, "version_replaced", "Health event is for an earlier guide version")


def chosen_guide(eligible, variant, accessible, rules):
    options = [item for item in eligible if item["facets"]["variant"] == variant
               and (not accessible or item["facets"]["accessible"])]
    bounded = [item for item in options if item["facets"]["queue_minutes"] <= rules["max_queue"]]
    return min(bounded, key=lambda item: (item["facets"]["queue_minutes"], item["id"]), default=None)


def compute(db, listing, current, when, data):
    rules = current.content
    visitor = revisions.identifier(data["visitor"])
    accessible = data.get("accessible", False)
    if type(accessible) is not bool:
        raise ValueError("accessible must be boolean")
    other = data.get("active_track")
    if other is not None:
        revisions.identifier(other)
    entries = catalog.qualified(listing, when, data.get("locale"))
    control = chosen_guide(entries, 0, accessible, rules)
    trial = chosen_guide(entries, 1, accessible, rules)
    state = "unavailable"
    if trial:
        relevant = signals.window(db, trial["id"], "guide-health", max(0, when-rules["lookback"]), when)
        recent = [r for r in relevant if r["details"]["version"] == trial["facets"]["catalog_version"]
                  and r["details"]["key"] == listing.key]
        state = circuit(recent, rules)
    assigned = bucket(visitor, rules["exclusive_track"])
    if other and other != rules["exclusive_track"]:
        reason = "exclusive"
    elif assigned >= rules["challenger_pct"]:
        reason = "control_bucket"
    elif state != "closed":
        reason = "circuit_" + state
    else:
        reason = "challenger"
    selected = trial if reason == "challenger" else control
    route = selected["id"] if selected else None
    return {"route": route, "catalog_version": selected["facets"]["catalog_version"] if selected else None,
            "queue_minutes": selected["facets"]["queue_minutes"] if selected else None,
            "visitor": visitor, "bucket": assigned, "circuit": state, "reason": reason,
            "track": rules["exclusive_track"]}


def check_queue(db, data):
    record = decisions.read(db, data["decision"])
    supplied = revisions.identifier(data["visitor"])
    if supplied != record["body"]["visitor"]:
        raise ServiceError(404, "assignment_missing", "No guide queue for this visitor")
    saved = record["body"]
    when = revisions.number(data["time"], record["created"])
    expired = when >= record["created"] + 60 * max(5, saved["queue_minutes"] or 0)
    return {"route": saved["route"] if not expired else None, "expired": expired,
            "reserved_version": saved["catalog_version"],
            "original_reason": saved["reason"], "disposition": record["disposition"]}


def traffic(db, data):
    listing = revisions.load(db, "catalog", data["key"])
    policy = revisions.load(db, "policy", data["key"])
    when = revisions.number(data["time"])
    rows = catalog.qualified(listing, when)
    return {"control": sum(r["facets"]["variant"] == 0 for r in rows),
            "trial": sum(r["facets"]["variant"] == 1 for r in rows),
            "share": policy.content["challenger_pct"], "release": policy.generation}


EXTRA_ACTIONS = {"read-guide-queue": check_queue, "inspect-guide-traffic": traffic}


def explain_bucket(db, data):
    current = revisions.load(db, "policy", data["key"])
    visitor = revisions.identifier(data["visitor"])
    band = bucket(visitor, current.content["exclusive_track"])
    return {"track": current.content["exclusive_track"], "bucket": band,
            "canary_bucket": band < current.content["challenger_pct"],
            "generation": current.generation}


EXTRA_ACTIONS["explain-guide-bucket"] = explain_bucket
