"""Persist shared Claim recovery records without granting execution authority."""

import sqlalchemy as sa
from alembic import op

revision = "0097_issue129_claim_operations"
down_revision = "0096_issue129_shared_storage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "claim_operations_v4",
        sa.Column("worker_id", sa.BigInteger(), nullable=False),
        sa.Column("worker_instance_id", sa.Uuid(), nullable=False),
        sa.Column("worker_instance_generation", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.Uuid(), nullable=False),
        sa.Column(
            "execution_id",
            sa.BigInteger(),
            sa.ForeignKey("executions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("dispatch_generation", sa.BigInteger(), nullable=False),
        sa.Column("proposal_digest", sa.String(64), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("response_ciphertext", sa.Text(), nullable=False),
        sa.Column("wire_size", sa.BigInteger(), nullable=False),
        sa.Column("prepare_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column(
            "attempt_id",
            sa.BigInteger(),
            sa.ForeignKey("execution_attempts.id", ondelete="RESTRICT"),
        ),
        sa.Column("retain_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint(
            "worker_id",
            "worker_instance_id",
            "worker_instance_generation",
            "message_id",
            name="pk_claim_operations_v4",
        ),
        sa.UniqueConstraint(
            "worker_id",
            "worker_instance_id",
            "worker_instance_generation",
            "message_id",
            name="uq_claim_operation_v4_message",
        ),
        sa.UniqueConstraint("proposal_digest", name="uq_claim_operation_v4_proposal_digest"),
        sa.UniqueConstraint("attempt_id", name="uq_claim_operation_v4_attempt"),
        sa.CheckConstraint(
            "worker_instance_generation > 0 AND dispatch_generation > 0",
            name="ck_claim_operation_v4_generations",
        ),
        sa.CheckConstraint(
            "state IN ('prepared', 'committed', 'completed')",
            name="ck_claim_operation_v4_state",
        ),
        sa.CheckConstraint("wire_size > 0", name="ck_claim_operation_v4_wire_size"),
        sa.CheckConstraint(
            "attempt_id IS NULL OR state = 'committed'",
            name="ck_claim_operation_v4_attempt_state",
        ),
        sa.CheckConstraint(
            "proposal_digest ~ '^[0-9a-f]{64}$' AND request_digest ~ '^[0-9a-f]{64}$'",
            name="ck_claim_operation_v4_digests",
        ),
        comment="Shared recovery record; not execution authorization.",
    )
    op.create_index("ix_claim_operations_v4_execution_id", "claim_operations_v4", ["execution_id"])
    op.create_index("ix_claim_operations_v4_retain_until", "claim_operations_v4", ["retain_until"])


def downgrade() -> None:
    op.execute("LOCK TABLE control_cluster_authority IN SHARE MODE")
    op.execute("LOCK TABLE claim_operations_v4 IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM control_cluster_authority
                     WHERE schema_revision = '0097_issue129_claim_operations') THEN
            RAISE EXCEPTION 'Registered Claim operation authority prevents downgrade';
          END IF;
          IF EXISTS (SELECT 1 FROM claim_operations_v4)
             OR EXISTS (
               SELECT 1 FROM pg_constraint
               WHERE contype = 'f' AND confrelid = 'claim_operations_v4'::regclass
             ) THEN
            RAISE EXCEPTION 'Claim operation recovery records or references prevent downgrade';
          END IF;
        END $$;
    """)
    op.drop_table("claim_operations_v4")
