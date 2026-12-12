"""Observe only discarded, never-claimed reservation-backed deliveries."""

from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from dlr.control.models import (
    Adapter,
    ClaimOperationV4,
    Execution,
    ExecutionAttempt,
    ExecutionOutbox,
    WorkerResourceReservation,
)
from dlr.control.services.dispatch import (
    DispatchMessage,
    deserialize_dispatch_message,
    serialize_dispatch_message,
    worker_routing_key,
)


def discarded_delivery(
    session: Session, message: DispatchMessage, *, worker_id: int, identity: UUID
) -> bool:
    """Read one committed business snapshot while the caller holds the Worker proof fence."""
    if message.target_worker_id != worker_id:
        return False
    execution, outbox, held = Execution, ExecutionOutbox, WorkerResourceReservation
    operation, attempt = ClaimOperationV4, ExecutionAttempt
    pending_claim = (
        select(operation.message_id)
        .where(
            or_(
                operation.message_id == message.message_id,
                (operation.execution_id == message.execution_id)
                & (operation.dispatch_generation == message.dispatch_generation),
            ),
            operation.state.in_(("prepared", "committed")),
        )
        .exists()
    )
    # A never-claimed hold has no Attempt ID. Also reject an unsettled Attempt
    # on this execution/Worker if the ledger cannot rule out local custody.
    pending_attempt = (
        select(attempt.id)
        .where(
            attempt.execution_id == message.execution_id,
            attempt.worker_id == worker_id,
            or_(
                attempt.status.in_(("claimed", "running")),
                attempt.cleanup_settled_at.is_(None),
                attempt.journal_retired_at.is_(None),
            ),
        )
        .exists()
    )
    row = session.execute(
        select(outbox.payload_json, outbox.payload_bytes)
        .select_from(outbox)
        .join(execution, execution.id == outbox.execution_id)
        .join(Adapter, Adapter.id == execution.adapter_id)
        .join(held, held.id == outbox.reservation_id)
        .where(
            outbox.execution_id == message.execution_id,
            outbox.dispatch_generation == message.dispatch_generation,
            outbox.message_id == message.message_id,
            outbox.routing_key == worker_routing_key(worker_id),
            outbox.status == "superseded",
            execution.requires_worker_reservation.is_(True),
            execution.dispatch_backend == "rabbitmq",
            execution.dispatch_generation > message.dispatch_generation,
            execution.adapter_id == message.adapter_id,
            execution.resource_class == message.resource_class,
            Adapter.language == message.language,
            held.execution_id == message.execution_id,
            held.dispatch_generation == message.dispatch_generation,
            held.worker_id == worker_id,
            held.worker_identity_id == identity,
            held.status == "released",
            held.released_at.is_not(None),
            held.attempt_id.is_(None),
            held.fencing_token.is_(None),
            ~pending_attempt,
            ~pending_claim,
        )
    ).one_or_none()
    if row is None or row.payload_json is None:
        return False
    return deserialize_dispatch_message(row.payload_json) == message and row.payload_bytes == len(
        serialize_dispatch_message(message)
    )
