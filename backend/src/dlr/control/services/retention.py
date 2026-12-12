"""Retryable, batched retention cleanup for terminal Executions.

Retention is intentionally independent of Webhook receipt.  A request path
must never delete history as a side effect of accepting a new call; the
periodic worker below applies the same rules to Webhook, Task and Schedule
rows.  Only terminal rows are selected, so a retry after interruption cannot
remove pending/running work.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import delete, exists, func, or_, select, text, tuple_
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.sql import Select

from dlr.common.config import settings
from dlr.control.models import (
    Adapter,
    AdapterExecutionSlot,
    ClaimOperationV4,
    Execution,
    ExecutionArtifactHold,
    ExecutionAttempt,
    ExecutionIdempotencyRecord,
    ExecutionInfrastructureIncident,
    ExecutionInputArtifactLease,
    ExecutionOutbox,
    WorkerCleanupIntentV4,
    WorkerResourceReservation,
)
from dlr.control.models.reliable_execution import OPEN_OUTBOX_STATES
from dlr.control.models.worker_capacity import OCCUPIED_RESERVATION_STATES
from dlr.control.services.attempt import TERMINAL_ATTEMPT_STATUSES
from dlr.control.services.background_control import reserve_page
from dlr.control.services.control_ha_capacity import assert_local_control, recheck_local_control
from dlr.control.services.execution import TERMINAL_STATUSES
from dlr.control.services.idempotency import cleanup_expired_records

logger = logging.getLogger("dlr.control.retention")


def _open_incident() -> Any:
    return exists(
        select(1).where(
            ExecutionInfrastructureIncident.execution_id == Execution.id,
            ExecutionInfrastructureIncident.status == "open",
        )
    ).correlate(Execution)


def _v4_attempt_protected() -> Any:
    cleanup_confirmed = exists(
        select(1).where(
            WorkerCleanupIntentV4.attempt_id == ExecutionAttempt.id,
            WorkerCleanupIntentV4.completion_id.is_not(None),
            WorkerCleanupIntentV4.completion_xid == WorkerCleanupIntentV4.writer_xid,
        )
    )
    archived = exists(
        select(1).where(Adapter.id == Execution.adapter_id, Adapter.archived_at.is_not(None))
    ).correlate(Execution)
    input_retained = exists(
        select(1).where(ExecutionInputArtifactLease.execution_id == Execution.id)
    ).correlate(Execution)
    replay_retained = exists(
        select(1).where(
            ExecutionArtifactHold.execution_id == Execution.id,
            ExecutionArtifactHold.purged_at.is_(None),
        )
    ).correlate(Execution)
    slot_held = exists(
        select(1).where(AdapterExecutionSlot.active_attempt_id == ExecutionAttempt.id)
    )
    history_held = or_(archived, input_retained, replay_retained, _open_incident())
    protected_attempt = exists(
        select(1).where(
            ExecutionAttempt.execution_id == Execution.id,
            ExecutionAttempt.worker_identity_id.is_not(None),
            or_(
                history_held,
                slot_held,
                ExecutionAttempt.cleanup_settled_at.is_(None),
                ExecutionAttempt.journal_retired_at.is_(None),
                ExecutionAttempt.status.not_in(TERMINAL_ATTEMPT_STATUSES),
                ~cleanup_confirmed,
            ),
        )
    )
    # An EXECUTE offer can already exist when no Attempt has committed.
    protected_offer = exists().where(ClaimOperationV4.execution_id == Execution.id, history_held)
    return or_(protected_attempt, protected_offer)


@dataclass(frozen=True)
class RetentionPolicy:
    trigger: str
    days: int
    max_per_adapter: int


@dataclass(frozen=True)
class RetentionReport:
    deleted: int
    batches: int
    failures: int
    elapsed_ms: int


def retention_policies() -> tuple[RetentionPolicy, ...]:
    """Return the current deployment policy without reading any log fields."""

    return (
        RetentionPolicy(
            "webhook",
            settings.execution_retention_webhook_days,
            settings.execution_retention_webhook_max_per_adapter,
        ),
        RetentionPolicy(
            "manual",
            settings.execution_retention_task_days,
            settings.execution_retention_task_max_per_adapter,
        ),
        RetentionPolicy(
            "schedule",
            settings.execution_retention_schedule_days,
            settings.execution_retention_schedule_max_per_adapter,
        ),
        RetentionPolicy(
            "subscription",
            settings.execution_retention_task_days,
            settings.execution_retention_task_max_per_adapter,
        ),
    )


def _retirable_executions() -> Select[tuple[int]]:
    from dlr.control.services.subscription_delivery import execution_protected

    return select(Execution.id).where(
        Execution.status.in_(TERMINAL_STATUSES),
        Execution.admission_released_at.is_not(None),
        ~execution_protected(),
        ~_v4_attempt_protected(),
        ~exists(
            select(1).where(
                ExecutionIdempotencyRecord.execution_id == Execution.id,
            )
        ),
        ~exists(
            select(1).where(
                ExecutionOutbox.execution_id == Execution.id,
                ExecutionOutbox.status.in_(OPEN_OUTBOX_STATES),
            )
        ),
        ~_reservation_protected(),
    )


def _terminal_query(policy: RetentionPolicy, adapter_id: int) -> Select[tuple[int]]:
    return _retirable_executions().where(
        Execution.adapter_id == adapter_id,
        Execution.trigger == policy.trigger,
        ~exists().where(
            ClaimOperationV4.execution_id == Execution.id,
            ClaimOperationV4.retain_until > func.now(),
        ),
    )


def _reservation_protected() -> Any:
    return exists().where(
        WorkerResourceReservation.execution_id == Execution.id,
        WorkerResourceReservation.status.in_(OCCUPIED_RESERVATION_STATES),
    )


def _adapter_ids(session: Session, policy: RetentionPolicy) -> list[int]:
    return list(
        session.scalars(
            select(Execution.adapter_id)
            .where(
                Execution.trigger == policy.trigger,
                Execution.status.in_(TERMINAL_STATUSES),
            )
            .distinct()
        )
    )


def _lock_history_parents(session: Session, ids: list[int]) -> None:
    if settings.control_ha_slot is not None:
        session.execute(text("SET LOCAL lock_timeout = '250ms'"))
    assert_local_control(session)
    # Serialize the recheck with Adapter archival before retiring any history.
    session.execute(
        select(Adapter.id)
        .where(Adapter.id.in_(select(Execution.adapter_id).where(Execution.id.in_(ids))))
        .order_by(Adapter.id)
        .with_for_update()
    ).all()
    # FK inserts take KEY SHARE on the parent. Recheck in a fresh statement
    # after these locks so an in-flight prepare cannot appear between deletes.
    session.execute(
        select(Execution.id).where(Execution.id.in_(ids)).order_by(Execution.id).with_for_update()
    ).all()


_CLAIM_KEY = (
    ClaimOperationV4.worker_id,
    ClaimOperationV4.worker_instance_id,
    ClaimOperationV4.worker_instance_generation,
    ClaimOperationV4.message_id,
)


def retire_expired_claims(
    session: Session,
    executions: Select[tuple[int]],
    *,
    page: list[tuple[Any, ...]] | None = None,
) -> None:
    """Retire unlocked offers under the parent locks, including permanent deletion."""
    claim = ClaimOperationV4
    # Redelivery locks the offer before its parents. Never wait in reverse order.
    # A skipped row keeps the parent protected by the caller's final existence check.
    removable = select(*_CLAIM_KEY).where(
        claim.execution_id.in_(executions.where(~_open_incident(), ~_reservation_protected())),
        claim.retain_until <= func.now(),
    )
    if page is not None:
        removable = removable.where(tuple_(*_CLAIM_KEY).in_(page))
    session.execute(
        delete(claim)
        .where(tuple_(*_CLAIM_KEY).in_(removable.with_for_update(skip_locked=True, of=claim)))
        .execution_options(synchronize_session=False)
    )


def _expire_claim_page(
    session: Session, batch_size: int, adapter_page: tuple[int, ...] | None
) -> None:
    # Keep the recovery ciphertext only while needed, even if Execution history
    # has a longer retention period. Limit this pass by operation, not just parent.
    claim = ClaimOperationV4
    key = _CLAIM_KEY
    eligible = _retirable_executions()
    if adapter_page is not None:
        eligible = eligible.where(Execution.adapter_id.in_(adapter_page))
    rows = list(
        session.execute(
            select(claim.execution_id, *key)
            .where(claim.retain_until <= func.now(), claim.execution_id.in_(eligible))
            .order_by(claim.retain_until, *key)
            .limit(batch_size)
        )
    )
    if not rows:
        return
    _lock_history_parents(session, sorted({row[0] for row in rows}))
    retire_expired_claims(session, eligible, page=[tuple(row[1:]) for row in rows])
    recheck_local_control(session)
    session.commit()


def _delete_batch(session: Session, ids: list[int]) -> int:
    if not ids:
        return 0
    _lock_history_parents(session, ids)
    eligible = _retirable_executions().where(Execution.id.in_(ids))
    retire_expired_claims(session, eligible)
    result = cast(
        Any,
        session.execute(
            delete(Execution).where(
                Execution.id.in_(eligible),
                ~exists().where(ClaimOperationV4.execution_id == Execution.id),
            )
        ),
    )
    deleted = int(result.rowcount or 0)
    recheck_local_control(session)
    session.commit()
    return deleted


def _cleanup_policy(
    session: Session,
    policy: RetentionPolicy,
    *,
    now: datetime,
    batch_size: int,
    adapter_page: tuple[int, ...] | None = None,
) -> tuple[int, int, int]:
    """Apply one policy, committing each small batch for safe interruption."""

    deleted = 0
    batches = 0
    failures = 0
    cutoff = now - timedelta(days=policy.days)

    for adapter_id in _adapter_ids(session, policy) if adapter_page is None else adapter_page:
        while True:
            stale_ids = list(
                session.scalars(
                    _terminal_query(policy, adapter_id)
                    .where(Execution.created_at < cutoff)
                    .order_by(Execution.created_at, Execution.id)
                    .limit(batch_size)
                )
            )
            if not stale_ids:
                break
            try:
                removed = _delete_batch(session, stale_ids)
                deleted += removed
                batches += 1
                if adapter_page is not None or not removed:
                    break
            except Exception:  # noqa: BLE001 - one batch must not stop retries
                session.rollback()
                failures += 1
                logger.warning(
                    "retention batch failed: trigger=%s adapter=%s reason=retry-next-cycle",
                    policy.trigger,
                    adapter_id,
                )
                break

        while True:
            over_limit_ids = list(
                session.scalars(
                    _terminal_query(policy, adapter_id)
                    .order_by(Execution.created_at.desc(), Execution.id.desc())
                    .offset(policy.max_per_adapter)
                    .limit(batch_size)
                )
            )
            if not over_limit_ids:
                break
            try:
                removed = _delete_batch(session, over_limit_ids)
                deleted += removed
                batches += 1
                if adapter_page is not None or not removed:
                    break
            except Exception:  # noqa: BLE001 - one batch must not stop retries
                session.rollback()
                failures += 1
                logger.warning(
                    "retention batch failed: trigger=%s adapter=%s reason=retry-next-cycle",
                    policy.trigger,
                    adapter_id,
                )
                break

    return deleted, batches, failures


def cleanup_execution_retention(
    session: Session, *, now: datetime | None = None
) -> RetentionReport:
    """Delete eligible terminal rows in bounded, independently committed batches.

    The query only selects Execution metadata (id, adapter, trigger, status,
    timestamp).  Deleting the row removes its JSON input/output and Text
    error/stdout/stderr together; none of those fields are logged.
    """

    started = time.monotonic()
    if now is None:
        from dlr.control.services.input_config import database_now

        effective_now = database_now(session)
    else:
        effective_now = now
    # Expired records are removed first, but only when their Execution is
    # already terminal.  Remaining records keep their FK and therefore keep
    # the associated Execution inside the promised replay window.
    cleanup_expired_records(session, now=effective_now)
    adapter_page = None
    if settings.control_ha_slot is not None:
        adapter_page = reserve_page(
            session,
            "execution_retention",
            select(Adapter.id).where(
                exists().where(
                    Execution.adapter_id == Adapter.id, Execution.status.in_(TERMINAL_STATUSES)
                )
            ),
            Adapter.id,
            limit=16,
        )
    try:
        _expire_claim_page(session, settings.execution_retention_batch_size, adapter_page)
    except OperationalError as error:
        if getattr(error.orig, "sqlstate", None) != "55P03":
            raise
        session.rollback()
        logger.warning("claim retention page skipped: reason=lock-timeout")
    total_deleted = 0
    total_batches = 0
    total_failures = 0
    for policy in retention_policies():
        deleted, batches, failures = _cleanup_policy(
            session,
            policy,
            now=effective_now,
            batch_size=settings.execution_retention_batch_size,
            adapter_page=adapter_page,
        )
        total_deleted += deleted
        total_batches += batches
        total_failures += failures

    elapsed_ms = int((time.monotonic() - started) * 1000)
    report = RetentionReport(total_deleted, total_batches, total_failures, elapsed_ms)
    logger.info(
        "retention cycle complete: deleted=%s batches=%s failures=%s elapsed_ms=%s",
        report.deleted,
        report.batches,
        report.failures,
        report.elapsed_ms,
    )
    return report


def _retention_tick() -> None:
    """Run one blocking cleanup cycle in a short-lived database session."""

    from dlr.control.db import SessionLocal

    with SessionLocal() as session:
        cleanup_execution_retention(session)


def _finalize_adapter_tick(after_adapter_id: int) -> int:
    from dlr.control.db import SessionLocal
    from dlr.control.services.adapter import finalize_one_v4_adapter_deletion

    with SessionLocal() as session:
        return finalize_one_v4_adapter_deletion(session, after_adapter_id=after_adapter_id) or 0


async def adapter_cleanup_loop() -> None:
    """Observe completed Worker cleanup independently of the retention interval."""
    cursor = 0
    while True:
        try:
            cursor = await asyncio.to_thread(_finalize_adapter_tick, cursor)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Adapter cleanup finalization tick failed")
        await asyncio.sleep(1)


async def retention_loop() -> None:
    """Periodic retention loop; a failed cycle is retried next interval."""

    logger.info(
        "retention loop started (interval=%.2fs batch_size=%s)",
        settings.execution_retention_interval_seconds,
        settings.execution_retention_batch_size,
    )
    while True:
        try:
            await asyncio.to_thread(_retention_tick)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - keep the service loop alive
            logger.exception("retention cycle crashed; retrying next interval")
        await asyncio.sleep(settings.execution_retention_interval_seconds)
