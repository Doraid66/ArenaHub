"""Run with python -m app.payments.worker after applying the database migrations."""

import logging
import time
from datetime import datetime, timedelta
from typing import NamedTuple
from uuid import UUID, uuid4

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.core.logging import setup_logging
from app.payments.models import Payment, PaymentJob, PaymentStatus
from app.payments.provider import MockPaymentClient, ProviderOutcome
from app.payments.repository import PaymentRepository, complete_job, release_job
from app.reservations.models import Reservation
from app.reservations.repository import ReservationRepository
from app.reservations.rules import effective_status

logger = logging.getLogger(__name__)
RETRY_DELAYS = (1, 2, 4)
MAX_CHARGE_ATTEMPTS = len(RETRY_DELAYS) + 1
REFUND_RETRY_DELAYS = (*RETRY_DELAYS, 8, 16, 30)


class Claim(NamedTuple):
    job_id: UUID
    booking_id: UUID
    token: UUID


class PaymentWorker:
    def __init__(self, sessions: sessionmaker[Session], provider: MockPaymentClient) -> None:
        self.sessions = sessions
        self.provider = provider
        self.lease_duration = timedelta(seconds=max(15, provider.timeout + 10))

    def run_once(self) -> bool:
        """Process one due job, with provider I/O between committed transactions."""
        claim = self._claim()
        if claim is None:
            return False
        dispatch = self._prepare(claim)
        if dispatch is not None:
            operation, charge_key, attempt = dispatch
            outcome = self.provider.send(operation, charge_key)
            self._finish(claim, outcome)
            logger.info("Payment %s attempt %s for booking %s returned %s",
                        operation, attempt, claim.booking_id, outcome or "no usable response")
        return True

    def _claim(self) -> Claim | None:
        with self.sessions.begin() as db:
            now = ReservationRepository(db).database_now()
            job = PaymentRepository(db).next_due(now)
            if job is None:
                return None
            token = uuid4()
            job.lease_token = token
            job.lease_expires_at = now + self.lease_duration
            return Claim(job.id, job.booking_id, token)

    def _lock_attempt(
        self, db: Session, claim: Claim,
    ) -> tuple[Reservation, Payment, PaymentJob, datetime] | None:
        reservations = ReservationRepository(db)
        booking = reservations.get_reservation(claim.booking_id)
        if booking is None:
            return None
        # Cancellation uses this same lock order. The claim transaction only locks the job.
        reservations.lock_reservation_family(booking.field_id)
        booking = reservations.get_reservation(claim.booking_id)
        payments = PaymentRepository(db)
        job = payments.lock_job(claim.job_id)
        now = reservations.database_now()
        if job.lease_token != claim.token or job.lease_expires_at is None or job.lease_expires_at <= now:
            return None
        payment = payments.get_payment(claim.booking_id)
        return booking, payment, job, now

    def _prepare(self, claim: Claim) -> tuple[str, UUID, int] | None:
        with self.sessions.begin() as db:
            attempt = self._lock_attempt(db, claim)
            if attempt is None:
                return None
            booking, payment, job, now = attempt
            if job.operation == "CHARGE":
                status = effective_status(booking.status, booking.hold_expires_at, now)
                if status != "HELD":
                    booking.status = status
                    PaymentRepository(db).stop_charge(payment, job, now, PaymentStatus.CANCELLED)
                    return None
                if job.attempts >= MAX_CHARGE_ATTEMPTS:
                    # A worker may have died after committing the final dispatch.
                    booking.status = "CANCELLED"
                    PaymentRepository(db).stop_charge(payment, job, now, PaymentStatus.FAILED)
                    return None
            job.attempts += 1
            job.lease_expires_at = now + self.lease_duration
            return job.operation, payment.charge_key, job.attempts

    def _finish(self, claim: Claim, outcome: ProviderOutcome | None) -> None:
        with self.sessions.begin() as db:
            attempt = self._lock_attempt(db, claim)
            if attempt is None:
                return
            booking, payment, job, now = attempt
            if job.operation == "REFUND":
                if outcome is None:
                    self._retry(job, now, REFUND_RETRY_DELAYS)
                else:
                    payment.status = PaymentStatus.REFUNDED if outcome == ProviderOutcome.REFUNDED else payment.unpaid_status
                    payment.unpaid_status = None
                    complete_job(job, now)
                return
            self._finish_charge(PaymentRepository(db), booking, payment, job, now, outcome)

    def _finish_charge(
        self, payments: PaymentRepository, booking: Reservation, payment: Payment, job: PaymentJob,
        now: datetime, outcome: ProviderOutcome | None,
    ) -> None:
        status = effective_status(booking.status, booking.hold_expires_at, now)
        if outcome in (ProviderOutcome.DECLINED, ProviderOutcome.CLOSED):
            booking.status = "CANCELLED"
            payment.status = PaymentStatus.DECLINED if outcome == ProviderOutcome.DECLINED else PaymentStatus.FAILED
            complete_job(job, now)
        elif outcome == ProviderOutcome.APPROVED and status == "HELD":
            booking.status = "CONFIRMED"
            payment.status = PaymentStatus.PAID
            complete_job(job, now)
        elif outcome is None and job.attempts >= MAX_CHARGE_ATTEMPTS:
            booking.status = "CANCELLED"
            payments.stop_charge(payment, job, now, PaymentStatus.FAILED)
        elif status != "HELD":
            booking.status = status
            payments.stop_charge(payment, job, now, PaymentStatus.CANCELLED)
        else:
            self._retry(job, now, RETRY_DELAYS)

    @staticmethod
    def _retry(job: PaymentJob, now: datetime, delays: tuple[int, ...]) -> None:
        delay = delays[min(job.attempts, len(delays)) - 1]
        job.available_at = now + timedelta(seconds=delay)
        release_job(job)


def main() -> None:
    settings = get_settings()
    setup_logging(settings.log_level)
    provider = MockPaymentClient(settings.payment_provider_url, settings.payment_timeout_seconds)
    worker = PaymentWorker(SessionLocal, provider)
    logger.info("Payment worker started")
    while True:
        try:
            if worker.run_once():
                continue
        except SQLAlchemyError as error:
            logger.warning("Payment worker database error: %s", type(error).__name__)
        time.sleep(0.5)


if __name__ == "__main__":
    main()
