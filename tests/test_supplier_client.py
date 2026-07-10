from decimal import Decimal

import httpx
import pytest

from app.integrations.supplier_client import HttpSupplierClient, SupplierClientError


def _install_transport(monkeypatch, handler):
    import app.integrations.supplier_client as supplier_client_module

    original_client = httpx.AsyncClient

    def _client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(supplier_client_module.httpx, "AsyncClient", _client_factory)


def _client() -> HttpSupplierClient:
    return HttpSupplierClient(base_url="https://supplier.example.com/api", api_key="test-key", name="autods")


@pytest.mark.asyncio
async def test_fetch_snapshot_happy_path(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/products/123"
        assert request.headers["Authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"cost": "12.50", "stock_quantity": 40, "currency": "USD"})

    _install_transport(monkeypatch, handler)
    snapshot = await _client().fetch_snapshot("123")

    assert snapshot.cost == Decimal("12.50")
    assert snapshot.stock_quantity == 40
    assert snapshot.currency == "USD"


@pytest.mark.asyncio
async def test_malformed_response_raises_supplier_client_error(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"cost": "not-a-number", "stock_quantity": 40, "currency": "USD"})

    _install_transport(monkeypatch, handler)
    with pytest.raises(SupplierClientError, match="malformed"):
        await _client().fetch_snapshot("123")


@pytest.mark.asyncio
async def test_missing_field_raises_supplier_client_error(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"cost": "12.50"})

    _install_transport(monkeypatch, handler)
    with pytest.raises(SupplierClientError, match="malformed"):
        await _client().fetch_snapshot("123")


@pytest.mark.asyncio
async def test_4xx_raises_non_retryable_error(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="not found")

    _install_transport(monkeypatch, handler)
    with pytest.raises(SupplierClientError, match="404"):
        await _client().fetch_snapshot("123")


@pytest.mark.asyncio
async def test_5xx_is_retried_then_succeeds(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, text="upstream unavailable")
        return httpx.Response(200, json={"cost": "9.99", "stock_quantity": 5, "currency": "USD"})

    _install_transport(monkeypatch, handler)

    import app.core.retry as retry_module

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", _no_sleep)

    snapshot = await _client().fetch_snapshot("123")
    assert snapshot.cost == Decimal("9.99")
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_persistent_5xx_exhausts_retries_and_raises_supplier_client_error(monkeypatch):
    """
    Day 25 failover drill: retry_with_backoff re-raises the last
    RetryableError once max_attempts is exhausted -- fetch_snapshot must
    convert that into SupplierClientError, the one exception type
    app.tasks.inventory_sync_tasks actually catches. Before this fix, a
    persistently unreachable supplier crashed the Celery task outright
    instead of being recorded as a sync failure.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream unavailable")

    _install_transport(monkeypatch, handler)

    import app.core.retry as retry_module

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", _no_sleep)

    with pytest.raises(SupplierClientError, match="exhausted retries"):
        await _client().fetch_snapshot("123")


def test_missing_config_raises_at_construction():
    with pytest.raises(SupplierClientError):
        HttpSupplierClient(base_url="", api_key="", name="autods")


@pytest.mark.asyncio
async def test_rate_limited_response_is_retried_with_retry_after(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, text="slow down")
        return httpx.Response(200, json={"cost": "1.00", "stock_quantity": 1, "currency": "USD"})

    _install_transport(monkeypatch, handler)

    import app.core.retry as retry_module

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", _no_sleep)

    snapshot = await _client().fetch_snapshot("123")
    assert snapshot.cost == Decimal("1.00")
    assert len(calls) == 2
