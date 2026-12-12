"""Shared Claim recovery record; never execution authorization."""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from dlr.control.model_base import Base


class ClaimOperationV4(Base):
    __tablename__ = "claim_operations_v4"
    __table_args__ = (
        UniqueConstraint(
            "worker_id",
            "worker_instance_id",
            "worker_instance_generation",
            "message_id",
            name="uq_claim_operation_v4_message",
        ),
        UniqueConstraint("proposal_digest", name="uq_claim_operation_v4_proposal_digest"),
        UniqueConstraint("attempt_id", name="uq_claim_operation_v4_attempt"),
        CheckConstraint(
            "worker_instance_generation > 0 AND dispatch_generation > 0",
            name="ck_claim_operation_v4_generations",
        ),
        CheckConstraint(
            "state IN ('prepared', 'committed', 'completed')",
            name="ck_claim_operation_v4_state",
        ),
        CheckConstraint("wire_size > 0", name="ck_claim_operation_v4_wire_size"),
        CheckConstraint(
            "attempt_id IS NULL OR state = 'committed'",
            name="ck_claim_operation_v4_attempt_state",
        ),
        CheckConstraint(
            "proposal_digest ~ '^[0-9a-f]{64}$' AND request_digest ~ '^[0-9a-f]{64}$'",
            name="ck_claim_operation_v4_digests",
        ),
        Index("ix_claim_operations_v4_execution_id", "execution_id"),
        Index("ix_claim_operations_v4_retain_until", "retain_until"),
        {"comment": "Shared recovery record; not execution authorization."},
    )

    worker_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    worker_instance_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    worker_instance_generation: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    execution_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("executions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    dispatch_generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    proposal_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    request_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    response_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    wire_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    prepare_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    state: Mapped[str] = mapped_column(String(12), nullable=False)
    attempt_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("execution_attempts.id", ondelete="RESTRICT"),
    )
    retain_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=func.now(), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=func.now(),
        server_default=func.now(),
        onupdate=func.now(),
    )
