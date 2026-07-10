"""
Day 11: outbound client for polling a dropshipping supplier's product
API for current cost/stock, backing the real-time inventory & price
sync daemon (app/tasks/inventory_sync_tasks.py).

IMPORTANT -- placeholder endpoint shape: AutoDS (Day 3, the primary
supplier) and the Day 3 [HIGH] secondary global supplier (Zendrop/CJ,
the backup) are both real third-party SaaS products, but neither's
account exists yet (#6/#7 in STATUS.md's BLOCKED-ON-HUMAN table), so
there is no verified API to build against. Rather than guess a
specific vendor's exact endpoint path and JSON schema and risk it being
confidently wrong, this client implements a generic "REST JSON over
HTTP, one GET per product, Bearer-token auth" shape, configurable via
base_url/api_key -- close to what most dropshipping/inventory APIs in
this space look like. When #6/#7 land: point AUTODS_API_BASE_URL /
BACKUP_SUPPLIER_API_BASE_URL at the real endpoints and adjust
`_parse_snapshot` below to match the real response body. Everything
else here -- retry/backoff, the throttle, the failover wiring, the
price recompute, the Shopify push -- does not need to change.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from decimal import Decimal, InvalidOperation

import httpx

from app.core.retry import RetryableError, retry_with_backoff
from app.services.inventory_sync import SupplierSnapshot


class SupplierClientError(Exception):
    """Non-retryable failure talking to a supplier API (bad config, malformed response, auth/client error)."""


class SupplierClient(ABC):
    @abstractmethod
    async def fetch_snapshot(self, source_product_id: str) -> SupplierSnapshot: ...


class HttpSupplierClient(SupplierClient):
    """
    Generic REST supplier client. Instantiated twice by the Celery task
    wiring -- once for the primary (AutoDS) role, once for the backup
    role -- with different base_url/api_key, so the failover decision in
    app/services/inventory_sync.py just means picking which instance to
    call, not a different code path.
    """

    def __init__(self, *, base_url: str, api_key: str, name: str):
        if not base_url or not api_key:
            raise SupplierClientError(f"{name} supplier client: base_url/api_key not configured")
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._name = name

    async def fetch_snapshot(self, source_product_id: str) -> SupplierSnapshot:
        async def _attempt() -> SupplierSnapshot:
            async with httpx.AsyncClient() as client:
                try:
                    response = await client.get(
                        f"{self._base_url}/products/{source_product_id}",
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
                    raise SupplierClientError(
                        f"{self._name}: request error {response.status_code}: {response.text}"
                    )

                return self._parse_snapshot(response.json())

        try:
            return await retry_with_backoff(_attempt, operation_name=f"{self._name}_fetch_snapshot")
        except RetryableError as exc:
            # Day 25 failover drill: retry_with_backoff re-raises the
            # last RetryableError once max_attempts is exhausted -- a
            # persistently unreachable supplier must still surface as
            # SupplierClientError, the one exception type
            # app.tasks.inventory_sync_tasks actually catches. Without
            # this, a sustained outage escaped as a bare RetryableError,
            # crashing the Celery task outright instead of recording a
            # sync failure and (eventually) failing over to backup.
            raise SupplierClientError(f"{self._name}: exhausted retries: {exc}") from exc

    def _parse_snapshot(self, body: dict) -> SupplierSnapshot:
        """Placeholder response shape -- see module docstring: {"cost", "stock_quantity", "currency"}."""
        try:
            return SupplierSnapshot(
                cost=Decimal(str(body["cost"])),
                stock_quantity=int(body["stock_quantity"]),
                currency=str(body["currency"]),
            )
        except (KeyError, InvalidOperation, TypeError, ValueError) as exc:
            raise SupplierClientError(f"{self._name}: malformed snapshot response: {body!r}") from exc
