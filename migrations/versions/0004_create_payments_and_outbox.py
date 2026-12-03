"""Persist one payment per booking and its background jobs."""

from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payments",
        sa.Column("booking_id", sa.Uuid(), nullable=False),
        sa.Column("charge_key", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("unpaid_status", sa.String(16), nullable=True),
        sa.PrimaryKeyConstraint("booking_id", name="pk_payments"),
        sa.ForeignKeyConstraint(
            ["booking_id"], ["reservations.id"], name="fk_payments_booking_id_reservations", ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("charge_key", name="uq_payments_charge_key"),
        sa.CheckConstraint(
            "status IN ('PENDING', 'PAID', 'DECLINED', 'FAILED', 'CANCELLED', 'REFUND_PENDING', 'REFUNDED')",
            name=op.f("ck_payments_valid_status"),
        ),
        sa.CheckConstraint(
            "(status = 'REFUND_PENDING' AND unpaid_status IN ('FAILED', 'CANCELLED') AND unpaid_status IS NOT NULL) "
            "OR (status <> 'REFUND_PENDING' AND unpaid_status IS NULL)",
            name=op.f("ck_payments_valid_unpaid_status"),
        ),
    )
    op.create_table(
        "payment_outbox",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("booking_id", sa.Uuid(), nullable=False),
        sa.Column("operation", sa.String(8), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_token", sa.Uuid(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_payment_outbox"),
        sa.ForeignKeyConstraint(
            ["booking_id"], ["payments.booking_id"], name="fk_payment_outbox_booking_id_payments", ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("booking_id", "operation", name="uq_payment_outbox_booking_id"),
        sa.CheckConstraint("operation IN ('CHARGE', 'REFUND')", name=op.f("ck_payment_outbox_valid_operation")),
        sa.CheckConstraint("attempts >= 0", name=op.f("ck_payment_outbox_nonnegative_attempts")),
        sa.CheckConstraint(
            "(lease_token IS NULL AND lease_expires_at IS NULL) "
            "OR (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL AND completed_at IS NULL)",
            name=op.f("ck_payment_outbox_valid_lease"),
        ),
    )
    op.create_index(
        "ix_payment_outbox_due", "payment_outbox", ["available_at", "id"],
        postgresql_where=sa.text("completed_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("payment_outbox")
    op.drop_table("payments")
