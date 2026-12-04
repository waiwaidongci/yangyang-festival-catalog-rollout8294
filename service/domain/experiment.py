"""Compatibility alias for the trial entry-rate / allocation subsystem.

The canonical implementation lives in :mod:`service.domain.trial`; this module
re-exports its public API so integrations importing the experiment-oriented
name keep working.
"""
from .trial import (  # noqa: F401
    ACTIONS,
    ARM_CONTROL,
    ARM_NEW,
    EVAL_PENDING,
    EVAL_READY,
    BOOST_ACTIVE,
    BOOST_REVOKED,
    configure,
    start_campaign,
    issue_number,
    record_gate,
    evaluate,
    grant_allocation,
    revoke_allocation,
    read_number,
    settle_number,
    trial_status,
    list_numbers,
    list_evaluations,
    list_boosts,
    ledger_page,
    compute_metrics,
    resolve_dispatch,
    present_boost,
)
