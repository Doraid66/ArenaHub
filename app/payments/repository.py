from datetime import datetime
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.payments.models import Payment, PaymentJob, PaymentStatus


class PaymentRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get_payment(self, booking_id: UUID) -> Payment | None:
        return self.db.get(Payment, booking_id, populate_existing=True)

    def add_payment(self, booking_id: UUID, now: datetime) -> None:
        self.db.add(Payment(booking_id=booking_id))
        self.db.flush()
        self.db.add(PaymentJob(booking_id=booking_id, operation="CHARGE", available_at=now))

    def next_due(self, now: datetime) -> PaymentJob | None:
        query = (
            select(PaymentJob)
            .where(
                PaymentJob.completed_at.is_(None),
                PaymentJob.available_at <= now,
                or_(PaymentJob.lease_expires_at.is_(None), PaymentJob.lease_expires_at <= now),
            )
            .order_by(PaymentJob.available_at, PaymentJob.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        return self.db.scalar(query)

    def lock_job(self, job_id: UUID) -> PaymentJob:
        return self.db.execute(select(PaymentJob).where(PaymentJob.id == job_id).with_for_update()).scalar_one()

    def lock_charge_job(self, booking_id: UUID) -> PaymentJob:
        query = select(PaymentJob).where(PaymentJob.booking_id == booking_id, PaymentJob.operation == "CHARGE")
        return self.db.execute(query.with_for_update()).scalar_one()

    def stop_charge(self, payment: Payment, job: PaymentJob, now: datetime, unpaid_status: PaymentStatus) -> None:
        """Close a charge job under the family lock and compensate if it was dispatched."""
        complete_job(job, now)
        if job.attempts == 0:
            payment.status = unpaid_status
            return
        payment.status = PaymentStatus.REFUND_PENDING
        payment.unpaid_status = unpaid_status
        self.db.add(PaymentJob(booking_id=payment.booking_id, operation="REFUND", available_at=now))


def release_job(job: PaymentJob) -> None:
    job.lease_token = None
    job.lease_expires_at = None


def complete_job(job: PaymentJob, now: datetime) -> None:
    job.completed_at = now
    release_job(job)
