"""
Day 13: sends WhatsApp Cloud API messages -- the Confirm/Cancel template
on a new COD order, and free-form acknowledgement replies within Meta's
24-hour session window (see app.services.whatsapp_state_machine).

Same shape as app.integrations.shopify_admin: a thin client over the
provider's REST API, retrying transient failures via
app.core.retry.retry_with_backoff, raising a clear non-retryable error
for anything else (missing config, 4xx, provider-side rejection).
"""
from __future__ import annotations

import httpx

from app.core.config import Settings
from app.core.retry import RetryableError, retry_with_backoff


class WhatsAppClientError(Exception):
    """Non-retryable failure talking to the WhatsApp Cloud API (bad input, auth failure, missing config)."""


def _to_wire_format(phone: str) -> str:
    """Meta's Cloud API takes the recipient as bare digits (country code first, no leading '+' or '0')."""
    return phone.lstrip("+")


class WhatsAppClient:
    def __init__(self, settings: Settings):
        if not settings.whatsapp_phone_number_id or not settings.whatsapp_access_token:
            raise WhatsAppClientError("WHATSAPP_PHONE_NUMBER_ID / WHATSAPP_ACCESS_TOKEN not configured")
        self._settings = settings
        self._url = (
            f"https://graph.facebook.com/{settings.whatsapp_api_version}/"
            f"{settings.whatsapp_phone_number_id}/messages"
        )
        self._headers = {
            "Authorization": f"Bearer {settings.whatsapp_access_token}",
            "Content-Type": "application/json",
        }

    async def _post(self, client: httpx.AsyncClient, body: dict) -> dict:
        async def _attempt() -> dict:
            try:
                response = await client.post(self._url, json=body, headers=self._headers, timeout=15.0)
            except httpx.ConnectError as exc:
                raise RetryableError(f"connection error: {exc}") from exc
            except httpx.TimeoutException as exc:
                raise RetryableError(f"timeout: {exc}") from exc

            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After")
                raise RetryableError(
                    "rate limited", retry_after_seconds=float(retry_after) if retry_after else None
                )
            if response.status_code >= 500:
                raise RetryableError(f"WhatsApp Cloud API server error: {response.status_code}")
            if response.status_code >= 400:
                raise WhatsAppClientError(f"WhatsApp Cloud API request error {response.status_code}: {response.text}")

            return response.json()

        return await retry_with_backoff(_attempt, operation_name="whatsapp_cloud_api")

    async def send_confirmation_template(
        self, *, phone: str, order_id: str, subtotal: str, currency: str
    ) -> str:
        """
        Day 13 [CRITICAL]: the Confirm/Cancel interactive template sent on
        a new COD order. Must never be called without prior opt-in --
        enforced by the caller (app.tasks.whatsapp_tasks), not here, since
        this client's only job is "send what I'm told to send."
        """
        body = {
            "messaging_product": "whatsapp",
            "to": _to_wire_format(phone),
            "type": "template",
            "template": {
                "name": self._settings.whatsapp_confirm_template_name,
                "language": {"code": "en_US"},
                "components": [
                    {
                        "type": "body",
                        "parameters": [
                            {"type": "text", "text": order_id},
                            {"type": "text", "text": f"{subtotal} {currency}"},
                        ],
                    }
                ],
            },
        }
        async with httpx.AsyncClient() as client:
            data = await self._post(client, body)
        return data["messages"][0]["id"]

    async def send_text(self, *, phone: str, body: str) -> str:
        """Free-form reply -- only valid within the 24h session window; callers must check that first."""
        payload = {
            "messaging_product": "whatsapp",
            "to": _to_wire_format(phone),
            "type": "text",
            "text": {"body": body},
        }
        async with httpx.AsyncClient() as client:
            data = await self._post(client, payload)
        return data["messages"][0]["id"]
