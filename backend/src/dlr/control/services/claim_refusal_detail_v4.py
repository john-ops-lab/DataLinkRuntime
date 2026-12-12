"""Non-sensitive branch names carried only on the Control's private Claim channel."""

from typing import Literal, get_args

ClaimRefusalDetail = Literal[
    "capacity_does_not_fit",
    "claim_attempt_number_changed",
    "claim_fence_changed",
    "claim_lease_within_margin",
    "claim_wire_digest_invalid",
    "claim_wire_digest_mismatch",
    "outbox_reservation_mismatch",
    "placement_requires_reservation",
    "reservation_missing",
    "reservation_invalid_at_entry",
    "reservation_invalid_before_commit",
    "target_worker_changed",
    "worker_capacity_not_ready",
    "worker_heartbeat_offline",
    "worker_isolation_capabilities",
    "worker_isolation_preflight",
    "worker_scheduling_inactive",
]

CLAIM_FINALIZE_DIAGNOSTIC_DETAILS = frozenset(get_args(ClaimRefusalDetail))
