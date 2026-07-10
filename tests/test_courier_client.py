from decimal import Decimal

import httpx
import pytest

from app.integrations.courier_client import CourierClientError, CourierWaybillRequest, HttpCourierClient


def _install_transport(monkeypatch, handler):
    import app.integrations.courier_client as courier_client_module

    original_client = httpx.AsyncClient

    def _client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(courier_client_module.httpx, "AsyncClient", _client_factory)


def _client() -> HttpCourierClient:
    return HttpCourierClient(base_url="https://courier.example.com/api", api_key="test-key", name="trax")


def _request(**overrides) -> CourierWaybillRequest:
    defaults = dict(
        order_reference="12345",
        customer_phone="03001234567",
        address_line="House 1, Street 2, Lahore",
        cod_amount=Decimal("1500"),
        currency="PKR",
    )
    defaults.update(overrides)
    return CourierWaybillRequest(**defaults)


@pytest.mark.asyncio
async def test_book_waybill_happy_path_with_quoted_fee(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/waybills"
        assert request.headers["Authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"waybill_number": "TRX-9988", "quoted_fee": "220.00"})

    _install_transport(monkeypatch, handler)
    result = await _client().book_waybill(_request())

    assert result.waybill_number == "TRX-9988"
    assert result.courier_name == "trax"
    assert result.quoted_fee == Decimal("220.00")


@pytest.mark.asyncio
async def test_book_waybill_without_quoted_fee_is_none(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"waybill_number": "TRX-9989"})

    _install_transport(monkeypatch, handler)
    result = await _client().book_waybill(_request())

    assert result.quoted_fee is None


@pytest.mark.asyncio
async def test_missing_waybill_number_raises(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"quoted_fee": "220.00"})

    _install_transport(monkeypatch, handler)
    with pytest.raises(CourierClientError, match="malformed"):
        await _client().book_waybill(_request())


@pytest.mark.asyncio
async def test_malformed_fee_raises(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"waybill_number": "TRX-1", "quoted_fee": "not-a-number"})

    _install_transport(monkeypatch, handler)
    with pytest.raises(CourierClientError, match="malformed"):
        await _client().book_waybill(_request())


@pytest.mark.asyncio
async def test_4xx_raises_non_retryable_error(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="bad request")

    _install_transport(monkeypatch, handler)
    with pytest.raises(CourierClientError, match="400"):
        await _client().book_waybill(_request())


@pytest.mark.asyncio
async def test_5xx_is_retried_then_succeeds(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, text="upstream unavailable")
        return httpx.Response(200, json={"waybill_number": "TRX-2"})

    _install_transport(monkeypatch, handler)

    import app.core.retry as retry_module

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", _no_sleep)

    result = await _client().book_waybill(_request())
    assert result.waybill_number == "TRX-2"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_persistent_5xx_exhausts_retries_and_raises_courier_client_error(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream unavailable")

    _install_transport(monkeypatch, handler)

    import app.core.retry as retry_module

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", _no_sleep)

    with pytest.raises(CourierClientError, match="exhausted retries"):
        await _client().book_waybill(_request())


def test_missing_config_raises_at_construction():
    with pytest.raises(CourierClientError):
        HttpCourierClient(base_url="", api_key="", name="trax")
