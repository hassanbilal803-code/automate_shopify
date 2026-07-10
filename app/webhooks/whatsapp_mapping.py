"""
Pure parsing for Meta WhatsApp Cloud API inbound webhook payloads. Same
rationale as app.webhooks.shopify_mapping: no I/O, so the payload-shape
logic is unit-testable without a live request.

Tolerant by design -- a status-update webhook (message delivered/read
receipts) has no `messages` key at all, and that's a normal, frequent
payload shape, not an error. This returns an empty list for anything that
isn't an actual inbound message rather than raising.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class InboundMessage:
    phone: str
    text: str | None  # free-text body, if type == "text"
    button_id: str | None  # interactive button reply id, if type == "interactive"
    # Meta's own per-message id ("wamid...") -- guaranteed unique and
    # stable across redeliveries of the same message, the WhatsApp
    # equivalent of Shopify's X-Shopify-Webhook-Id header. Used for
    # webhook idempotency in app.webhooks.whatsapp. `None` only if Meta
    # ever sends a message object without one (not observed in their
    # documented payload shape, but the dedup path fails open rather
    # than crash if it happens).
    message_id: str | None


def parse_inbound_messages(payload: dict) -> list[InboundMessage]:
    messages: list[InboundMessage] = []

    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            for raw_message in value.get("messages") or []:
                phone = raw_message.get("from")
                if not phone:
                    continue

                message_type = raw_message.get("type")
                text: str | None = None
                button_id: str | None = None

                if message_type == "text":
                    text = (raw_message.get("text") or {}).get("body")
                elif message_type == "interactive":
                    interactive = raw_message.get("interactive") or {}
                    if interactive.get("type") == "button_reply":
                        button_id = (interactive.get("button_reply") or {}).get("id")

                if text is None and button_id is None:
                    # Some other message type (image, location, status
                    # callback shape, ...) -- nothing for the state
                    # machine to act on.
                    continue

                messages.append(
                    InboundMessage(phone=phone, text=text, button_id=button_id, message_id=raw_message.get("id"))
                )

    return messages
