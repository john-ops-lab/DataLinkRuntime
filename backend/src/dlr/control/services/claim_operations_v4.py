"""Durable, encrypted Claim operation identity and recovery transitions."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, defer

from dlr.common.worker_protocol_v4 import V4_LEASE_CLOCK_MARGIN_NS
from dlr.control.models import (
    ClaimOperationV4,
    Execution,
    ExecutionOutbox,
    WorkerResourceReservation,
)
from dlr.control.services import secrets, worker_availability
from dlr.control.services.dispatch import (
    DispatchMessage,
    deserialize_dispatch_message,
    serialize_dispatch_message,
)
from dlr.control.services.worker_claim_v4 import ClaimProposal


class ClaimOperationError(Exception):
    """The shared Claim record is absent, conflicting or invalid."""


@dataclass(frozen=True)
class StoredClaimOperation:
    proposal_token: str = field(repr=False)
    decision: str
    response_wire: bytes = field(repr=False)
    message: DispatchMessage
    proposal: ClaimProposal | None
    state: str
    attempt_id: int | None
    prepare_until: datetime
    confirm_until: datetime | None


def _digest_token(token: str) -> str:
    if type(token) is not str or re.fullmatch(r"[A-Za-z0-9_-]{43}", token) is None:
        raise ClaimOperationError("Claim proposal unavailable")
    return hashlib.sha256(token.encode()).hexdigest()


def _request_digest(message: DispatchMessage) -> str:
    if type(message) is not DispatchMessage:
        raise ClaimOperationError("Claim dispatch unavailable")
    return hashlib.sha256(serialize_dispatch_message(message)).hexdigest()


def _seal(
    *,
    proposal_token: str,
    decision: str,
    response_wire: bytes,
    proposal: ClaimProposal | None,
    confirm_until: datetime | None = None,
) -> str:
    if (
        decision not in {"EXECUTE", "ACK_NOOP", "DEFER", "REJECT_DLQ", "PAUSE_CONSUMER"}
        or type(response_wire) is not bytes
        or not response_wire
        or (decision == "EXECUTE") != (proposal is not None)
    ):
        raise ClaimOperationError("Claim response unavailable")
    _digest_token(proposal_token)
    proposal_record: dict[str, object] | None = None
    if proposal is not None:
        proposal_record = {
            "attempt_id": proposal.attempt_id,
            "attempt_no": proposal.attempt_no,
            "fencing_token": proposal.fencing_token,
            "lease_expires_at": proposal.lease_expires_at.isoformat(),
            "claim_token": proposal.claim_token,
            "cleanup_token": proposal.cleanup_token,
            "wire_digest": proposal.wire_digest.hex(),
        }
    document = {
        "version": 2,
        "proposal_token": proposal_token,
        "decision": decision,
        "response_wire": base64.b64encode(response_wire).decode(),
        "proposal": proposal_record,
        "confirm_until": confirm_until.isoformat() if confirm_until is not None else None,
    }
    return secrets.encrypt_fields({"operation": json.dumps(document, separators=(",", ":"))})


def _message(session: Session, row: ClaimOperationV4) -> DispatchMessage:
    outbox = session.scalar(
        select(ExecutionOutbox).where(ExecutionOutbox.message_id == row.message_id)
    )
    if (
        outbox is None
        or outbox.execution_id != row.execution_id
        or outbox.dispatch_generation != row.dispatch_generation
        or outbox.payload_json is None
    ):
        raise ClaimOperationError("Claim dispatch unavailable")
    message = deserialize_dispatch_message(outbox.payload_json)
    if (
        message.target_worker_id != row.worker_id
        or hashlib.sha256(serialize_dispatch_message(message)).hexdigest() != row.request_digest
    ):
        raise ClaimOperationError("Claim dispatch unavailable")
    return message


def open_record(session: Session, row: ClaimOperationV4) -> StoredClaimOperation:
    try:
        fields = secrets.decrypt_fields(row.response_ciphertext)
        document = json.loads(fields["operation"])
        if (
            type(document) is not dict
            or set(document)
            not in (
                {"version", "proposal_token", "decision", "response_wire", "proposal"},
                {
                    "version",
                    "proposal_token",
                    "decision",
                    "response_wire",
                    "proposal",
                    "confirm_until",
                },
            )
            or document["version"] not in (1, 2)
            or type(document["proposal_token"]) is not str
            or _digest_token(document["proposal_token"]) != row.proposal_digest
            or type(document["decision"]) is not str
            or type(document["response_wire"]) is not str
        ):
            raise ClaimOperationError("Claim operation unavailable")
        confirm_until = document.get("confirm_until")
        if confirm_until is not None:
            if type(confirm_until) is not str:
                raise ClaimOperationError("Claim operation unavailable")
            confirm_until = datetime.fromisoformat(confirm_until)
            if confirm_until.utcoffset() is None:
                raise ClaimOperationError("Claim operation unavailable")
        decision = document["decision"]
        wire = base64.b64decode(document["response_wire"], validate=True)
        raw = document["proposal"]
        proposal = None
        if raw is not None:
            if type(raw) is not dict or set(raw) != {
                "attempt_id",
                "attempt_no",
                "fencing_token",
                "lease_expires_at",
                "claim_token",
                "cleanup_token",
                "wire_digest",
            }:
                raise ClaimOperationError("Claim operation unavailable")
            proposal = ClaimProposal(
                raw["attempt_id"],
                raw["attempt_no"],
                raw["fencing_token"],
                datetime.fromisoformat(raw["lease_expires_at"]),
                raw["claim_token"],
                raw["cleanup_token"],
                bytes.fromhex(raw["wire_digest"]),
            )
        if (
            decision not in {"EXECUTE", "ACK_NOOP", "DEFER", "REJECT_DLQ", "PAUSE_CONSUMER"}
            or not wire
            or len(wire) != row.wire_size
            or (proposal is not None and hashlib.sha256(wire).digest() != proposal.wire_digest)
            or (decision == "EXECUTE") != (proposal is not None)
            or row.state not in {"prepared", "committed", "completed"}
            or (row.state == "committed") != (row.attempt_id is not None)
            or (row.state == "prepared" and decision != "EXECUTE")
            or (row.state == "completed" and decision == "EXECUTE")
        ):
            raise ClaimOperationError("Claim operation unavailable")
        return StoredClaimOperation(
            document["proposal_token"],
            decision,
            wire,
            _message(session, row),
            proposal,
            row.state,
            row.attempt_id,
            row.prepare_until,
            confirm_until,
        )
    except ClaimOperationError:
        raise
    except Exception as error:
        raise ClaimOperationError("Claim operation unavailable") from error


def record_for_message(
    session: Session,
    *,
    worker_id: int,
    instance_id: UUID,
    generation: int,
    message: DispatchMessage,
) -> ClaimOperationV4 | None:
    """Lock the identity before business locks. The ciphertext stays in PostgreSQL."""
    row = session.scalar(
        select(ClaimOperationV4)
        .options(defer(ClaimOperationV4.response_ciphertext))
        .where(
            ClaimOperationV4.worker_id == worker_id,
            ClaimOperationV4.worker_instance_id == instance_id,
            ClaimOperationV4.worker_instance_generation == generation,
            ClaimOperationV4.message_id == message.message_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is not None and (
        row.execution_id != message.execution_id
        or row.dispatch_generation != message.dispatch_generation
        or row.request_digest != _request_digest(message)
    ):
        raise ClaimOperationError("Claim operation conflict")
    return row


def prepare_operation(
    session: Session,
    *,
    worker_id: int,
    instance_id: UUID,
    generation: int,
    message: DispatchMessage,
    proposal_token: str,
    decision: str,
    response_wire: bytes,
    proposal: ClaimProposal,
    prepare_until: datetime,
    retain_until: datetime,
    check_authority: Callable[[], None],
) -> StoredClaimOperation | None:
    """Persist this offer, or return None when a competing caller already owns it."""
    if (
        type(worker_id) is not int
        or worker_id != message.target_worker_id
        or type(instance_id) is not UUID
        or type(generation) is not int
        or generation <= 0
        or decision != "EXECUTE"
        or not isinstance(proposal, ClaimProposal)
        or hashlib.sha256(response_wire).digest() != proposal.wire_digest
        or prepare_until.utcoffset() is None
        or retain_until.utcoffset() is None
    ):
        raise ClaimOperationError("Claim operation unavailable")
    cutoff = min(prepare_until, proposal.lease_expires_at)
    if cutoff <= worker_availability.current_time(session) or cutoff > retain_until:
        raise ClaimOperationError("Claim preparation expired")
    check_authority()
    identity = dict(
        worker_id=worker_id,
        worker_instance_id=instance_id,
        worker_instance_generation=generation,
        message_id=message.message_id,
    )
    ciphertext = _seal(
        proposal_token=proposal_token,
        decision=decision,
        response_wire=response_wire,
        proposal=proposal,
    )
    values = dict(
        proposal_digest=_digest_token(proposal_token),
        response_ciphertext=ciphertext,
        state="prepared",
        attempt_id=None,
        wire_size=len(response_wire),
        prepare_until=cutoff,
        retain_until=retain_until,
    )
    # Limit conflict handling to this message. A token collision or any other
    # constraint failure must abort the transaction and its Control fence.
    inserted = session.scalar(
        insert(ClaimOperationV4)
        .values(
            **identity,
            **values,
            execution_id=message.execution_id,
            dispatch_generation=message.dispatch_generation,
            request_digest=_request_digest(message),
        )
        .on_conflict_do_nothing(index_elements=list(identity))
        .returning(ClaimOperationV4.proposal_digest)
    )
    if inserted is None:
        row = record_for_message(
            session,
            worker_id=worker_id,
            instance_id=instance_id,
            generation=generation,
            message=message,
        )
        if row is None:
            raise ClaimOperationError("Claim operation unavailable")
        if row.state != "completed" and (
            row.state != "prepared" or row.prepare_until > worker_availability.current_time(session)
        ):
            # The caller must reauthenticate before opening somebody else's offer.
            check_authority()
            return None
        row.proposal_digest = _digest_token(proposal_token)
        row.response_ciphertext = ciphertext
        row.state, row.attempt_id = "prepared", None
        row.wire_size, row.prepare_until, row.retain_until = (
            len(response_wire),
            cutoff,
            retain_until,
        )
        session.flush()
    # This transaction owns the proposal row. Serialize a new offer with the
    # Execution lock taken by reservation invalidation, then read the binding
    # in a fresh statement. An already committed or live existing offer takes
    # the unchanged early return above.
    reserved_generation = session.scalar(
        select(Execution.dispatch_generation)
        .where(
            Execution.id == message.execution_id, Execution.requires_worker_reservation.is_(True)
        )
        .with_for_update(read=True)
    )
    if reserved_generation is not None:
        if reserved_generation != message.dispatch_generation:
            raise ClaimOperationError("Claim dispatch no longer current")
        held = WorkerResourceReservation
        current = session.scalar(
            select(held.id)
            .select_from(ExecutionOutbox)
            .join(held, held.id == ExecutionOutbox.reservation_id)
            .where(
                ExecutionOutbox.execution_id == message.execution_id,
                ExecutionOutbox.dispatch_generation == message.dispatch_generation,
                ExecutionOutbox.message_id == message.message_id,
                ExecutionOutbox.status.in_(("pending", "published")),
                held.execution_id == message.execution_id,
                held.dispatch_generation == message.dispatch_generation,
                held.instance_id == instance_id,
                held.instance_generation == generation,
                held.worker_id == worker_id,
                held.status == "held",
                held.attempt_id.is_(None),
                held.held_until > worker_availability.current_time(session),
            )
        )
        if current is None:
            raise ClaimOperationError("Claim reservation no longer current")
    if worker_availability.current_time(session) >= cutoff:
        raise ClaimOperationError("Claim preparation expired")
    check_authority()
    session.commit()
    return StoredClaimOperation(
        proposal_token, decision, response_wire, message, proposal, "prepared", None, cutoff, None
    )


def bind_confirm_deadline(
    session: Session,
    *,
    proposal_token: str,
    stored: StoredClaimOperation,
    confirm_until: datetime,
) -> StoredClaimOperation:
    """Freeze the Worker's original confirmation cutoff in the encrypted operation."""

    row = session.scalar(
        select(ClaimOperationV4)
        .where(ClaimOperationV4.proposal_digest == _digest_token(proposal_token))
        .with_for_update()
    )
    if (
        row is None
        or stored.proposal is None
        or stored.state != "prepared"
        or confirm_until.utcoffset() is None
        or confirm_until > stored.prepare_until
    ):
        raise ClaimOperationError("Claim confirmation unavailable")
    if stored.confirm_until is not None:
        if stored.confirm_until <= confirm_until:
            return stored
        confirm_until = stored.confirm_until
    row.response_ciphertext = _seal(
        proposal_token=stored.proposal_token,
        decision=stored.decision,
        response_wire=stored.response_wire,
        proposal=stored.proposal,
        confirm_until=confirm_until,
    )
    session.flush()
    return StoredClaimOperation(
        stored.proposal_token,
        stored.decision,
        stored.response_wire,
        stored.message,
        stored.proposal,
        stored.state,
        stored.attempt_id,
        stored.prepare_until,
        confirm_until,
    )


def load_operation(
    session: Session,
    *,
    proposal_token: str,
    for_update: bool = False,
    identity: tuple[int, UUID, int] | None = None,
    live_only: bool = False,
) -> StoredClaimOperation:
    query = select(ClaimOperationV4).where(
        ClaimOperationV4.proposal_digest == _digest_token(proposal_token)
    )
    if identity is not None:
        worker_id, instance_id, generation = identity
        query = query.where(
            ClaimOperationV4.worker_id == worker_id,
            ClaimOperationV4.worker_instance_id == instance_id,
            ClaimOperationV4.worker_instance_generation == generation,
        )
    if live_only:
        query = query.where(
            ClaimOperationV4.prepare_until > worker_availability.current_time(session)
        )
    if for_update:
        query = query.with_for_update()
    row = session.scalar(query)
    if row is None:
        raise ClaimOperationError("Claim operation unavailable")
    return open_record(session, row)


def commit_operation(
    session: Session, *, proposal_token: str, attempt_id: int, lease_expires_at: datetime
) -> None:
    """Mark the operation in the same transaction that creates the Attempt."""
    row = session.scalar(
        select(ClaimOperationV4)
        .where(ClaimOperationV4.proposal_digest == _digest_token(proposal_token))
        .with_for_update()
    )
    now = worker_availability.current_time(session)
    if (
        row is None
        or row.state != "prepared"
        or row.attempt_id is not None
        or row.prepare_until <= now
        or type(attempt_id) is not int
        or attempt_id <= 0
        or type(lease_expires_at) is not datetime
        or lease_expires_at <= now + timedelta(microseconds=V4_LEASE_CLOCK_MARGIN_NS // 1000)
    ):
        raise ClaimOperationError("Claim operation unavailable")
    stored = open_record(session, row)
    if stored.confirm_until is None or stored.confirm_until <= now:
        raise ClaimOperationError("Claim operation unavailable")
    row.state = "committed"
    row.attempt_id = attempt_id
    session.flush()
