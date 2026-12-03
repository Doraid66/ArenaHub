import json
from enum import StrEnum
from http.client import HTTPException
from urllib.request import Request, urlopen
from uuid import UUID


class ProviderOutcome(StrEnum):
    APPROVED = "APPROVED"
    DECLINED = "DECLINED"
    REFUNDED = "REFUNDED"
    CLOSED = "CLOSED"


class MockPaymentClient:
    def __init__(self, base_url: str, timeout: float) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def send(self, operation: str, charge_key: UUID) -> ProviderOutcome | None:
        request = Request(
            f"{self.base_url}/{operation.lower()}",
            data=b"",
            headers={"Idempotency-Key": str(charge_key)},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                body = json.load(response)
            outcome = ProviderOutcome(body["outcome"])
        except (OSError, HTTPException, ValueError, KeyError, TypeError):
            return None

        expected = {ProviderOutcome.CLOSED}
        if operation == "CHARGE":
            expected.update((ProviderOutcome.APPROVED, ProviderOutcome.DECLINED))
        else:
            expected.add(ProviderOutcome.REFUNDED)
        return outcome if outcome in expected else None
