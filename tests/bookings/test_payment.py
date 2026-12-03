import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from socket import AF_INET, SOCK_STREAM, socket
from threading import Barrier, Thread
from unittest.mock import Mock, call
from uuid import UUID, uuid4

import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.auth.demo_accounts import DEMO_PLAYER_1_ID, DEMO_PLAYER_2_ID
from app.catalog.demo_data import BASKETBALL_COURT_ID
from app.core.database import SessionLocal
from app.core.principal import Principal
from app.payments.models import Payment, PaymentJob
from app.payments.provider import MockPaymentClient, ProviderOutcome
from app.payments.worker import PaymentWorker
from app.reservations.models import Reservation
from app.reservations.repository import ReservationRepository
from app.reservations.service import ReservationService
from mock_payment_provider.main import Mode, create_app

OWNER = Principal(DEMO_PLAYER_1_ID)
OTHER = Principal(DEMO_PLAYER_2_ID)


@pytest.fixture
def clock(service, monkeypatch):
    now = [service.repository.database_now()]
    monkeypatch.setattr(ReservationRepository, "database_now", lambda self: now[0])
    return now


@pytest.fixture
def payment(service, window):
    hold = service.create_hold(OWNER, BASKETBALL_COURT_ID, *window, "hold")
    booking_id = UUID(hold["id"])
    service.start_payment(OWNER, booking_id, "payment")
    return booking_id


@pytest.fixture
def provider():
    client = Mock(spec=MockPaymentClient)
    client.timeout = 2
    return client


def test_payment_endpoint_accepts_and_replays(anon_client, auth_headers, window, booking_db, provider):
    hold_path = f"/fields/{BASKETBALL_COURT_ID}/bookings"
    hold_headers = {**auth_headers["owner"], "Idempotency-Key": "same-text"}
    body = {"start": window[0].isoformat(), "end": window[1].isoformat()}
    hold = anon_client.post(hold_path, json=body, headers=hold_headers).json()
    assert "payment_status" not in hold
    booking_path = f"/bookings/{hold['id']}"
    pay_path = f"{booking_path}/payment"
    assert anon_client.post(pay_path, headers={"Idempotency-Key": "same-text"}).status_code == 401
    assert anon_client.post(pay_path, headers=auth_headers["owner"]).status_code == 422
    assert anon_client.post(pay_path, headers={**auth_headers["other"], "Idempotency-Key": "same-text"}).status_code == 404
    assert anon_client.post(f"/bookings/{uuid4()}/payment", headers=hold_headers).status_code == 404

    accepted = anon_client.post(pay_path, headers=hold_headers)
    assert accepted.status_code == 202
    assert accepted.headers["Location"] == booking_path
    assert accepted.json() == {"booking_id": hold["id"], "payment_status": "PENDING"}
    pending = anon_client.get(booking_path, headers=auth_headers["owner"]).json()
    assert (pending["status"], pending["payment_status"]) == ("HELD", "PENDING")
    assert booking_db.scalar(select(func.count()).select_from(PaymentJob)) == 1
    assert anon_client.post(pay_path, headers={**auth_headers["owner"], "Idempotency-Key": "another"}).status_code == 409

    provider.send.return_value = ProviderOutcome.APPROVED
    assert PaymentWorker(SessionLocal, provider).run_once()
    assert anon_client.post(pay_path, headers=hold_headers).json() == accepted.json()
    assert anon_client.post(hold_path, json=body, headers=hold_headers).json() == hold
    booking = anon_client.get(booking_path, headers=auth_headers["owner"]).json()
    assert (booking["status"], booking["payment_status"]) == ("CONFIRMED", "PAID")


def test_concurrent_payment_requests_queue_one_job(anon_client, auth_headers, service, window, booking_db):
    booking = service.create_hold(OWNER, BASKETBALL_COURT_ID, *window, "hold")
    path = f"/bookings/{booking['id']}/payment"
    start = Barrier(3)

    def submit(key):
        start.wait(timeout=10)
        return anon_client.post(path, headers={**auth_headers["owner"], "Idempotency-Key": key}).status_code

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(submit, ["payment", "payment", "payment"]))
    assert results == [202, 202, 202]
    assert booking_db.scalar(select(func.count()).select_from(Payment)) == 1
    assert booking_db.scalar(select(func.count()).select_from(PaymentJob)) == 1


def test_confirmed_payment_occupies_slot_past_original_expiry(clock, payment, provider, service, window):
    provider.send.return_value = ProviderOutcome.APPROVED
    assert PaymentWorker(SessionLocal, provider).run_once()
    booking = service.get_booking(OWNER, payment)
    clock[0] += timedelta(days=1)
    assert (booking["status"], booking["payment_status"]) == ("CONFIRMED", "PAID")
    assert not service.is_available(BASKETBALL_COURT_ID, *window)


def test_decline_releases_slot_without_retries(payment, provider, service, window):
    provider.send.return_value = ProviderOutcome.DECLINED
    worker = PaymentWorker(SessionLocal, provider)
    assert worker.run_once()
    assert not worker.run_once()
    booking = service.get_booking(OWNER, payment)
    assert (booking["status"], booking["payment_status"]) == ("CANCELLED", "DECLINED")
    assert service.is_available(BASKETBALL_COURT_ID, *window)
    provider.send.assert_called_once()


def test_exhausted_attempts_release_slot_and_retry_refund(clock, payment, provider, service, window, booking_db):
    provider.send.side_effect = [None, None, None, None, None, ProviderOutcome.REFUNDED]
    worker = PaymentWorker(SessionLocal, provider)
    charge_key = booking_db.get(Payment, payment).charge_key
    for delay in (1, 2, 4):
        assert worker.run_once()
        clock[0] += timedelta(seconds=delay, microseconds=-1)
        assert not worker.run_once()
        clock[0] += timedelta(microseconds=1)
    assert worker.run_once()
    assert provider.send.call_args_list == [call("CHARGE", charge_key)] * 4
    booking = service.get_booking(OWNER, payment)
    assert (booking["status"], booking["payment_status"]) == ("CANCELLED", "REFUND_PENDING")
    assert service.is_available(BASKETBALL_COURT_ID, *window)
    assert worker.run_once()
    assert not worker.run_once()
    clock[0] += timedelta(seconds=1)
    assert worker.run_once()
    assert provider.send.call_args_list[-2:] == [call("REFUND", charge_key)] * 2
    assert service.get_booking(OWNER, payment)["payment_status"] == "REFUNDED"


def test_late_approval_refunds_and_preserves_replacement(clock, payment, provider, service, window):
    # Only the hold expires during the provider request. The worker's lease stays valid.
    expiry = clock[0] + timedelta(seconds=1)
    with SessionLocal.begin() as db:
        db.get(Reservation, payment).hold_expires_at = expiry

    def send_at_expiry(operation, charge_key):
        if operation == "REFUND":
            return ProviderOutcome.REFUNDED
        clock[0] = expiry
        with SessionLocal() as db:
            ReservationService(db).create_hold(OTHER, BASKETBALL_COURT_ID, *window, "replacement")
        return ProviderOutcome.APPROVED

    provider.send.side_effect = send_at_expiry
    worker = PaymentWorker(SessionLocal, provider)
    assert worker.run_once()
    booking = service.get_booking(OWNER, payment)
    assert (booking["status"], booking["payment_status"]) == ("EXPIRED", "REFUND_PENDING")
    assert worker.run_once()
    assert service.get_booking(OWNER, payment)["payment_status"] == "REFUNDED"
    assert not service.is_available(BASKETBALL_COURT_ID, *window)


def test_expired_payment_is_skipped_before_first_dispatch(clock, payment, provider, service):
    clock[0] += timedelta(days=1)
    worker = PaymentWorker(SessionLocal, provider)
    assert worker.run_once()
    assert not worker.run_once()
    provider.send.assert_not_called()
    booking = service.get_booking(OWNER, payment)
    assert (booking["status"], booking["payment_status"]) == ("EXPIRED", "CANCELLED")


def test_cancellation_during_charge_fences_the_worker(payment, provider, service):
    def send(operation, charge_key):
        if operation == "REFUND":
            return ProviderOutcome.REFUNDED
        service.cancel_booking(OWNER, payment)
        return ProviderOutcome.APPROVED

    provider.send.side_effect = send
    worker = PaymentWorker(SessionLocal, provider)
    assert worker.run_once()
    assert worker.run_once()
    booking = service.get_booking(OWNER, payment)
    assert (booking["status"], booking["payment_status"]) == ("CANCELLED", "REFUNDED")
    service.cancel_booking(OWNER, payment)
    assert not worker.run_once()


def test_new_worker_recovers_a_lost_dispatch(clock, payment, provider, service):
    provider.send.return_value = ProviderOutcome.APPROVED
    old_worker = PaymentWorker(SessionLocal, provider)
    abandoned = old_worker._claim()
    assert abandoned is not None
    operation, charge_key, _ = old_worker._prepare(abandoned)
    provider.send(operation, charge_key)
    new_worker = PaymentWorker(SessionLocal, provider)
    assert not new_worker.run_once()
    clock[0] += old_worker.lease_duration
    assert new_worker.run_once()
    old_worker._finish(abandoned, ProviderOutcome.DECLINED)
    assert provider.send.call_args_list == [call("CHARGE", charge_key)] * 2
    assert service.get_booking(OWNER, payment)["payment_status"] == "PAID"


def test_provider_http_timeout_does_not_charge_twice(tmp_path, clock, payment, service):
    ledger = tmp_path / "payments.sqlite3"
    mock_provider = create_app(ledger, Mode.SLOW_ONCE, delay_seconds=1.5)
    server = uvicorn.Server(uvicorn.Config(mock_provider, log_level="warning", timeout_graceful_shutdown=2))
    with socket(AF_INET, SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            worker = PaymentWorker(SessionLocal, MockPaymentClient(f"http://127.0.0.1:{port}", timeout=0.75))
            assert worker.run_once()
            assert service.get_booking(OWNER, payment)["payment_status"] == "PENDING"
            clock[0] += timedelta(seconds=1)
            assert worker.run_once()
            assert service.get_booking(OWNER, payment)["payment_status"] == "PAID"
            with closing(sqlite3.connect(ledger)) as db:
                assert db.execute("SELECT outcome FROM charges").fetchall() == [("APPROVED",)]
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


def test_provider_persists_refunds_and_blocks_late_charge(tmp_path):
    ledger = tmp_path / "payments.sqlite3"
    charged = {"Idempotency-Key": str(uuid4())}
    closed = {"Idempotency-Key": str(uuid4())}
    with TestClient(create_app(ledger)) as client:
        assert client.post("/charge", headers=charged).json() == {"outcome": "APPROVED"}
        assert client.post("/refund", headers=charged).json() == {"outcome": "REFUNDED"}
        assert client.post("/refund", headers=closed).json() == {"outcome": "CLOSED"}
    with TestClient(create_app(ledger)) as restarted:
        assert restarted.post("/refund", headers=charged).json() == {"outcome": "REFUNDED"}
        for headers in (charged, closed):
            assert restarted.post("/charge", headers=headers).json() == {"outcome": "CLOSED"}
