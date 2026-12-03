from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, UniqueConstraint, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class PaymentStatus(StrEnum):
    PENDING = "PENDING"
    PAID = "PAID"
    DECLINED = "DECLINED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    REFUND_PENDING = "REFUND_PENDING"
    REFUNDED = "REFUNDED"


class Payment(Base):
    __tablename__ = "payments"
    __table_args__ = (
        UniqueConstraint("charge_key"),
        CheckConstraint(
            "status IN ('PENDING', 'PAID', 'DECLINED', 'FAILED', 'CANCELLED', 'REFUND_PENDING', 'REFUNDED')",
            name="valid_status",
        ),
        CheckConstraint(
            "(status = 'REFUND_PENDING' AND unpaid_status IN ('FAILED', 'CANCELLED') AND unpaid_status IS NOT NULL) "
            "OR (status <> 'REFUND_PENDING' AND unpaid_status IS NULL)",
            name="valid_unpaid_status",
        ),
    )

    booking_id: Mapped[UUID] = mapped_column(ForeignKey("reservations.id", ondelete="RESTRICT"), primary_key=True)
    charge_key: Mapped[UUID] = mapped_column(Uuid, default=uuid4)
    status: Mapped[PaymentStatus] = mapped_column(String(16), default=PaymentStatus.PENDING)
    unpaid_status: Mapped[PaymentStatus | None] = mapped_column(String(16))


class PaymentJob(Base):
    __tablename__ = "payment_outbox"
    __table_args__ = (
        UniqueConstraint("booking_id", "operation"),
        CheckConstraint("operation IN ('CHARGE', 'REFUND')", name="valid_operation"),
        CheckConstraint("attempts >= 0", name="nonnegative_attempts"),
        CheckConstraint(
            "(lease_token IS NULL AND lease_expires_at IS NULL) "
            "OR (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL AND completed_at IS NULL)",
            name="valid_lease",
        ),
        Index("ix_payment_outbox_due", "available_at", "id", postgresql_where=text("completed_at IS NULL")),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    booking_id: Mapped[UUID] = mapped_column(ForeignKey("payments.booking_id", ondelete="RESTRICT"))
    operation: Mapped[str] = mapped_column(String(8))
    attempts: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[UUID | None] = mapped_column(Uuid)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
