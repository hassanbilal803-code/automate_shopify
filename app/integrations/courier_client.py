"""
Day 22: outbound client for booking a courier waybill on a WhatsApp-
confirmed COD order, backing app/tasks/courier_tasks.py.

IMPORTANT -- placeholder endpoint shape: Trax and PostEx are both real
Pakistani courier APIs, but neither's contract exists yet (#12 in
STATUS.md's BLOCKED-ON-HUMAN table) -- there is no verified API to build
against, same situation as Day 11's supplier client. Rather than guess a
specific courier's exact endpoint path and JSON schema and risk it being
confidently wrong, this client implements a generic "REST JSON over
HTTP, one POST per waybill, Bearer-token auth" shape, configurable via
base_url/api_key. When #12 lands: point TRAX_API_BASE_URL/TRAX_API_KEY
(or the PostEx equivalents) at the real endpoint and adjust
`_parse_waybill_response`/the request body shape below to match the
real API. Everything else here -- retry/backoff, the Trax-then-PostEx
selection, the Celery orchestration -- does not need to change.

Also worth noting honestly: this app doesn't track parcel weight/
dimensions anywhere (no field on Product or Order for it), and Order
only stores a single combined `address_line` string, not structured
city/postal fields -- both are real Pakistani courier APIs' typical
inputs. The request body below sends what this app actually has today;
extending Product/Order to carry weight and structured address fields
is a follow-up once a real courier's required fields are known, not
something to guess now.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import httpx

from app.core.retry import RetryableError, retry_with_backoff


class CourierClientError(Exception):
    """Non-retryable failure talking to a courier API (bad config, malformed response, auth/client error)."""


@dataclass(frozen=True)
class CourierWaybillRequest:
    order_reference: str
    customer_phone: str
    address_line: str
    cod_amount: Decimal
    currency: str


@dataclass(frozen=True)
class CourierWaybillResult:
    waybill_number: str
    courier_name: str
    # Some courier APIs quote the real fee at booking time (zone/weight-
    # dependent); others only settle it later. `None` means genuinely
    # not returned by this booking call -- never a fabricated number.
    quoted_fee: Decimal | None


class CourierClient(ABC):
    @abstractmethod
    async def book_waybill(self, request: CourierWaybillRequest) -> CourierWaybillResult: ...


class HttpCourierClient(CourierClient):
    def __init__(self, *, base_url: str, api_key: str, name: str):
        if not base_url or not api_key:
            raise CourierClientError(f"{name} courier client: base_url/api_key not configured")
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._name = name

    async def book_waybill(self, request: CourierWaybillRequest) -> CourierWaybillResult:
        async def _attempt() -> CourierWaybillResult:
            async with httpx.AsyncClient() as client:
                try:
                    response = await client.post(
                        f"{self._base_url}/waybills",
                        json={
                            "order_reference": request.order_reference,
                            "customer_phone": request.customer_phone,
                            "address_line": request.address_line,
                            "cod_amount": str(request.cod_amount),
                            "currency": request.currency,
                        },
                        headers={"Authorization": f"Bearer {self._api_key}"},
                        timeout=15.0,
                    )
                except httpx.ConnectError as exc:
                    raise RetryableError(f"{self._name}: connection error: {exc}") from exc
                except httpx.TimeoutException as exc:
                    raise RetryableError(f"{self._name}: timeout: {exc}") from exc

                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After")
                    raise RetryableError(
                        f"{self._name}: rate limited",
                        retry_after_seconds=float(retry_after) if retry_after else None,
                    )
                if response.status_code >= 500:
                    raise RetryableError(f"{self._name}: server error {response.status_code}")
                if response.status_code >= 400:
                    raise CourierClientError(
                        f"{self._name}: request error {response.status_code}: {response.text}"
                    )

                return self._parse_waybill_response(response.json())

        try:
            return await retry_with_backoff(_attempt, operation_name=f"{self._name}_book_waybill")
        except RetryableError as exc:
            # Same reasoning as HttpSupplierClient/ShopifyPublisher's
            # Day 25 fix: retry_with_backoff re-raises the last
            # RetryableError once max_attempts is exhausted -- convert
            # to this client's own domain error so the one caller of
            # this client (app.tasks.courier_tasks) only ever needs to
            # catch CourierClientError, not a bare RetryableError too.
            raise CourierClientError(f"{self._name}: exhausted retries: {exc}") from exc

    def _parse_waybill_response(self, body: dict) -> CourierWaybillResult:
        """Placeholder response shape -- see module docstring: {"waybill_number", "quoted_fee"?}."""
        try:
            waybill_number = str(body["waybill_number"])
        except (KeyError, TypeError) as exc:
            raise CourierClientError(f"{self._name}: malformed waybill response: {body!r}") from exc

        raw_fee = body.get("quoted_fee")
        quoted_fee: Decimal | None
        if raw_fee is None:
            quoted_fee = None
        else:
            try:
                quoted_fee = Decimal(str(raw_fee))
            except InvalidOperation as exc:
                raise CourierClientError(f"{self._name}: malformed waybill response: {body!r}") from exc

        return CourierWaybillResult(waybill_number=waybill_number, courier_name=self._name, quoted_fee=quoted_fee)
