import httpx
import pytest

from app.core.config import Settings
from app.integrations.whatsapp_client import WhatsAppClient, WhatsAppClientError


def _settings(**overrides) -> Settings:
    defaults = dict(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost/db",
        REDIS_URL="redis://localhost:6379/0",
        WHATSAPP_PHONE_NUMBER_ID="1234567890",
        WHATSAPP_ACCESS_TOKEN="test-token",
        WHATSAPP_API_VERSION="v21.0",
        WHATSAPP_CONFIRM_TEMPLATE_NAME="order_confirmation_cod",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _install_transport(monkeypatch, handler):
    import app.integrations.whatsapp_client as whatsapp_client_module

    original_client = httpx.AsyncClient

    def _client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(whatsapp_client_module.httpx, "AsyncClient", _client_factory)


@pytest.mark.asyncio
async def test_send_confirmation_template_happy_path(monkeypatch):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = request.read()
        return httpx.Response(200, json={"messages": [{"id": "wamid.abc123"}]})

    _install_transport(monkeypatch, handler)
    client = WhatsAppClient(_settings())

    message_id = await client.send_confirmation_template(
        phone="+923001234567", order_id="900123", subtotal="1500", currency="PKR"
    )

    assert message_id == "wamid.abc123"
    assert "1234567890/messages" in captured["url"]
    assert captured["auth"] == "Bearer test-token"
    import json

    body = json.loads(captured["body"])
    assert body["to"] == "923001234567"  # leading '+' stripped
    assert body["template"]["name"] == "order_confirmation_cod"


@pytest.mark.asyncio
async def test_send_text_happy_path(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"messages": [{"id": "wamid.xyz"}]})

    _install_transport(monkeypatch, handler)
    client = WhatsAppClient(_settings())

    message_id = await client.send_text(phone="923001234567", body="Thanks!")
    assert message_id == "wamid.xyz"


@pytest.mark.asyncio
async def test_4xx_raises_non_retryable(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "invalid phone number"}})

    _install_transport(monkeypatch, handler)
    client = WhatsAppClient(_settings())

    with pytest.raises(WhatsAppClientError, match="400"):
        await client.send_text(phone="923001234567", body="hi")


@pytest.mark.asyncio
async def test_5xx_is_retried_then_succeeds(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, text="upstream unavailable")
        return httpx.Response(200, json={"messages": [{"id": "wamid.retry-ok"}]})

    _install_transport(monkeypatch, handler)

    import app.core.retry as retry_module

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", _no_sleep)

    client = WhatsAppClient(_settings())
    message_id = await client.send_text(phone="923001234567", body="hi")

    assert message_id == "wamid.retry-ok"
    assert len(calls) == 2


def test_missing_config_raises_at_construction():
    settings = _settings(WHATSAPP_PHONE_NUMBER_ID=None, WHATSAPP_ACCESS_TOKEN=None)
    with pytest.raises(WhatsAppClientError):
        WhatsAppClient(settings)
