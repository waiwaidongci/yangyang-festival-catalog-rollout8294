"""Wire catalog and policy release, event intake and delivery boundaries."""
from . import catalog, decisions, policy, revisions, signals, trial


def configure(db):
    revisions.configure(db)
    signals.configure(db)
    decisions.configure(db)
    trial.configure(db)


def stage_policy(db, data):
    return revisions.stage(db, "policy", data["key"], policy.validate(data["policy"]))


def release_policy(db, data):
    return revisions.promote(db, "policy", data["key"], data["revision"],
                             data["generation"], data["reason"])


def policy_history(db, data):
    return {"history": revisions.history(db, "policy", data["key"], data.get("limit", 20))}


def compare_policies(db, data):
    return revisions.changes(db, "policy", data["key"], data["old"], data["new"])


def record_signal(db, data):
    policy.check_signal(db, data)
    return signals.append(db, data, policy.OBSERVATIONS)


def advance_signal(db, data):
    if data["kind"] not in policy.OBSERVATIONS:
        raise ValueError("Unknown signal kind")
    return signals.advance(db, data["kind"], data["closed_before"], data["expected"])


def output(db, data):
    known = decisions.reuse(db, data)
    if known is not None:
        return known
    key = revisions.identifier(data["key"])
    when = revisions.number(data["time"])
    listing = revisions.load(db, "catalog", key)
    current = revisions.load(db, "policy", key)
    body = policy.compute(db, listing, current, when, data)
    return decisions.commit(db, key, when, data, [listing, current], body)


def count_outcomes(db, data):
    result = decisions.status_totals(db, data)
    return result | {"terminal": sorted(policy.DISPOSITIONS)}


ACTIONS = {
    "stage-catalog": lambda db, data: catalog.stage(db, data, policy.candidate),
    "publish-catalog": catalog.release,
    "browse-catalog": catalog.browse,
    "catalog-changes": catalog.compare,
    "catalog-suggest": catalog.suggest,
    "stage-policy": stage_policy,
    "publish-policy": release_policy,
    "policy-history": policy_history,
    "policy-changes": compare_policies,
    "record-signal": record_signal,
    "close-signal-window": advance_signal,
    "signal-diagnostics": lambda db, data: signals.diagnostics(db, data, policy.OBSERVATIONS),
    "signal-export": lambda db, data: signals.event_page(db, data, policy.OBSERVATIONS),
    policy.ACTION: output,
    "inspect-decision": decisions.inspect,
    "list-decisions": decisions.list_recent,
    "close-decision": lambda db, data: decisions.finish(db, data, policy.DISPOSITIONS),
    "outcome-totals": count_outcomes,
}

ACTIONS.update(policy.EXTRA_ACTIONS)
ACTIONS.update(trial.ACTIONS)

# Deduplication for the delivery action is handled by its domain identifier and
# reports stale source generations on retries. Other writes have natural keys.
REPLAY_ACTIONS = {"record-signal", "stage-catalog", "stage-policy",
                  "start-trial", "issue-trial-number", "record-gate",
                  "grant-allocation", "revoke-allocation", "settle-trial-number"}
