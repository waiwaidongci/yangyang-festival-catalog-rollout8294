"""Compatibility alias for the festival trial rollout subsystem.

Canonical implementation: :mod:`service.domain.trial`.
"""
from .trial import (  # noqa: F401
    ACTIONS,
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
)
