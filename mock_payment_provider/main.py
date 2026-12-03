import asyncio
import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from enum import StrEnum
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import FastAPI, Header
from fastapi.concurrency import run_in_threadpool


class Mode(StrEnum):
    APPROVE = "approve"
    DECLINE = "decline"
    SLOW_ONCE = "slow-once"
    SLOW = "slow"


def charge(path: Path, key: str, initial_outcome: str) -> tuple[str, bool]:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        created = db.execute(
            "INSERT INTO charges (charge_key, outcome) VALUES (?, ?) ON CONFLICT DO NOTHING",
            (key, initial_outcome),
        ).rowcount == 1
        outcome, = db.execute("SELECT outcome FROM charges WHERE charge_key = ?", (key,)).fetchone()
    return ("CLOSED" if outcome == "REFUNDED" else outcome), created


def refund_or_close(path: Path, key: str) -> str:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """INSERT INTO charges (charge_key, outcome) VALUES (?, 'CLOSED')
               ON CONFLICT(charge_key) DO UPDATE SET outcome = 'REFUNDED'
               WHERE charges.outcome = 'APPROVED'""",
            (key,),
        )
        outcome, = db.execute("SELECT outcome FROM charges WHERE charge_key = ?", (key,)).fetchone()
    return "REFUNDED" if outcome == "REFUNDED" else "CLOSED"


def create_app(path: Path, mode: Mode = Mode.APPROVE, delay_seconds: float = 3) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS charges (
                    charge_key TEXT PRIMARY KEY,
                    outcome TEXT NOT NULL CHECK (outcome IN ('APPROVED', 'DECLINED', 'CLOSED', 'REFUNDED'))
                )""",
            )
        yield

    provider = FastAPI(title="ArenaHub Mock Payment Provider", lifespan=lifespan)

    @provider.post("/charge")
    async def mock_charge(charge_key: Annotated[UUID, Header(alias="Idempotency-Key")]) -> dict[str, str]:
        initial_outcome = "DECLINED" if mode == Mode.DECLINE else "APPROVED"
        outcome, created = await run_in_threadpool(charge, path, str(charge_key), initial_outcome)
        # Commit first so retrying a lost response returns the original outcome.
        if mode == Mode.SLOW or (mode == Mode.SLOW_ONCE and created):
            await asyncio.sleep(delay_seconds)
        return {"outcome": outcome}

    @provider.post("/refund")
    def mock_refund(charge_key: Annotated[UUID, Header(alias="Idempotency-Key")]) -> dict[str, str]:
        return {"outcome": refund_or_close(path, str(charge_key))}

    return provider


app = create_app(
    Path(os.environ.get("MOCK_PAYMENT_LEDGER", "mock-payments.sqlite3")),
    Mode(os.environ.get("MOCK_PAYMENT_MODE", Mode.APPROVE)),
    float(os.environ.get("MOCK_PAYMENT_DELAY_SECONDS", "3")),
)
