"""
Day 13/14: /webhook/whatsapp

Meta requires two things this route must support:
  - GET: the subscription verification handshake (hub.challenge echo).
  - POST: signed message/status payloads, verified via X-Hub-Signature-256.

BLOCKED-ON-HUMAN (see STATUS.md, P0.6): this route is inert until Meta
Business verification and WhatsApp Business API approval complete —
WHATSAPP_APP_SECRET and WHATSAPP_VERIFY_TOKEN stay empty until then.
The route is safe to deploy in that state: with no secret configured it
rejects every POST rather than accepting unverifiable traffic.

Day 13 [CRITICAL] / Day 14 [HIGH]: every inbound message is classified
(app.services.whatsapp_state_machine), matched to the order it's replying
about, and routed to one of confirm / cancel / human fallback / ignore --
never acted on below the configured confidence threshold. The reply itself
is sent asynchronously (app.tasks.whatsapp_tasks.send_order_state_ack) so
a slow or failing outbound call never holds up Meta's expected fast 2xx.

CLAUDE.md's production bar: "every webhook handler verifies its signature
and is idempotent" -- this route had the former but not the latter until
this session's audit caught it (the Shopify webhooks got Day 7's
idempotency treatment; this one, built later on Day 13/14, never did).
Meta redelivers a webhook on anything short of a timely 200, same as
Shopify, and without a dedup guard a redelivered inbound message would be
reprocessed in full -- re-classified, re-logged, and (worse) a second
free-text ack sent to the real customer and a second courier-waybill
enqueue attempted on confirm. Keyed per-message (not per-delivery, unlike
Shopify) on each message's own `id` ("wamid...") via
app.webhooks.whatsapp_mapping.InboundMessage.message_id, since a single
webhook POST can legitimately batch more than one distinct message.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import redis.exceptions
from fastapi import APIRouter, HTTPException, Query, Request, Response, status

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.core.idempotency import claim_webhook_delivery, release_webhook_delivery
from app.core.redis_client import get_redis
from app.core.security import verify_meta_hmac
from app.models.order import OrderStatus
from app.models.whatsapp_message import MessageDirection
from app.repositories import order_repo, whatsapp_repo
from app.services.whatsapp_state_machine import (
    ClassificationResult,
    ReplyAction,
    classify_button_reply,
    classify_free_text_reply,
    decide_next_action,
)
from app.webhooks.whatsapp_mapping import InboundMessage, parse_inbound_messages

logger = logging.getLogger("webhooks.whatsapp")

router = APIRouter(prefix="/webhook", tags=["webhooks"])


async def _claim_or_503(redis_client, message_id: str, *, namespace: str) -> bool:
    """Same Redis-outage-becomes-a-clean-503 reasoning as the Shopify webhooks' identically-named helper."""
    try:
        return await claim_webhook_delivery(redis_client, message_id, namespace=namespace)
    except redis.exceptions.RedisError as exc:
        logger.error("Redis unreachable while claiming WhatsApp message_id=%s: %s", message_id, exc)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="temporarily unavailable") from None


@router.get("/whatsapp")
async def verify_subscription(
    hub_mode: str = Query(default="", alias="hub.mode"),
    hub_verify_token: str = Query(default="", alias="hub.verify_token"),
    hub_challenge: str = Query(default="", alias="hub.challenge"),
):
    settings = get_settings()
    if not settings.whatsapp_verify_token:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="whatsapp not configured")

    if hub_mode != "subscribe" or hub_verify_token != settings.whatsapp_verify_token:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="verification token mismatch")

    return Response(content=hub_challenge, media_type="text/plain")


def _classify(message: InboundMessage) -> ClassificationResult:
    if message.button_id is not None:
        return classify_button_reply(message.button_id)
    return classify_free_text_reply(message.text or "")


@dataclass(frozen=True)
class _HandledMessage:
    order_id: int
    action: str
    # Module 7 extension (AI conversation responder): set only when
    # `action` is ROUTE_TO_HUMAN and the inbound message was free text
    # (not an unrecognized button) -- gives the caller what it needs to
    # attempt an AI reply before waiting on the existing human queue.
    conversation_message_log_id: int | None = None
    conversation_inbound_text: str | None = None


async def _handle_inbound_message(session, message: InboundMessage, *, settings) -> _HandledMessage | None:
    """
    All DB writes for one message, nothing else -- deliberately returns
    what to enqueue instead of calling `.delay()` itself, so the caller
    can commit first. Found necessary on re-review: enqueuing here,
    before the caller's commit, is exactly the "Celery task fires for a
    DB write that then gets rolled back" bug class the Shopify webhooks'
    commit-then-enqueue ordering already avoids -- see receive_message's
    docstring comment for the concrete failure mode this caused.
    """
    classification = _classify(message)
    body = message.text if message.text is not None else f"[button:{message.button_id}]"
    now = datetime.now(timezone.utc)

    order = await order_repo.get_pending_confirmation_by_phone(session, message.phone)
    if order is None:
        # No matching order to act on -- still log it so a human can
        # review (wrong number, a message about an already-resolved
        # order, etc.) rather than silently dropping it.
        await whatsapp_repo.log_message(
            session,
            phone=message.phone,
            direction=MessageDirection.INBOUND,
            body=body,
            confidence=classification.confidence,
            routed_to_human=True,
        )
        logger.info("Inbound WhatsApp message from %s matched no pending order", message.phone)
        return None

    await order_repo.update_last_customer_message_at(session, order, at=now)

    action = decide_next_action(
        order_is_pending_confirmation=(order.status == OrderStatus.PENDING_CONFIRMATION),
        classification=classification,
        confidence_threshold=settings.whatsapp_hitl_confidence_threshold,
    )

    inbound_log = await whatsapp_repo.log_message(
        session,
        order_id=order.id,
        phone=message.phone,
        direction=MessageDirection.INBOUND,
        body=body,
        confidence=classification.confidence,
        routed_to_human=(action == ReplyAction.ROUTE_TO_HUMAN),
    )

    if action == ReplyAction.CONFIRM_ORDER:
        await order_repo.mark_confirmed(session, order)
    elif action == ReplyAction.CANCEL_ORDER:
        await order_repo.mark_cancelled(session, order)
    elif action == ReplyAction.ROUTE_TO_HUMAN and message.button_id is None and message.text:
        # Module 7 extension: a free-text message we couldn't classify
        # as a clear confirm/cancel is exactly the case an AI
        # conversation reply might resolve without waiting on a human --
        # an unrecognized *button* id has no natural-language question
        # to answer, so that case (vanishingly rare in practice, since
        # only two buttons exist) skips straight to the human queue as
        # before.
        logger.info("order_id=%s inbound message resulted in %s", order.id, action.value)
        return _HandledMessage(
            order_id=order.id,
            action=action.value,
            conversation_message_log_id=inbound_log.id,
            conversation_inbound_text=message.text,
        )
    else:
        # ROUTE_TO_HUMAN (button case) or IGNORE: no state change, no automated reply.
        logger.info("order_id=%s inbound message resulted in %s", order.id, action.value)
        return None

    logger.info("order_id=%s inbound message resulted in %s", order.id, action.value)
    return _HandledMessage(order_id=order.id, action=action.value)


def _enqueue_reply_tasks(order_id: int, action: str) -> None:
    """Imported lazily (not at module scope) so importing this router doesn't require a configured Celery broker."""
    from app.tasks.whatsapp_tasks import send_order_state_ack

    send_order_state_ack.delay(order_id, action)

    # Day 22: a confirmed COD order needs a courier waybill booked --
    # only on confirmation, never on cancel/hold/ignore.
    if action == ReplyAction.CONFIRM_ORDER.value:
        from app.tasks.courier_tasks import generate_waybill_for_order

        generate_waybill_for_order.delay(order_id)

        # Module 6 extension: a confirmed order also needs a real supplier
        # order placed for any discovery:cjdropshipping-sourced line item
        # (see app.tasks.supplier_order_tasks -- it no-ops for every other
        # line item origin, so this is safe to enqueue unconditionally).
        from app.tasks.supplier_order_tasks import place_supplier_orders_for_order

        place_supplier_orders_for_order.delay(order_id)


def _enqueue_conversation_reply_task(order_id: int, message_log_id: int, inbound_text: str) -> None:
    """Module 7 extension: imported lazily for the same reason as _enqueue_reply_tasks above."""
    from app.tasks.conversation_tasks import generate_conversation_reply_task

    generate_conversation_reply_task.delay(order_id, message_log_id, inbound_text)


@router.post("/whatsapp", status_code=status.HTTP_200_OK)
async def receive_message(request: Request):
    settings = get_settings()
    raw_body = await request.body()

    if not settings.whatsapp_app_secret:
        logger.error("WHATSAPP_APP_SECRET is not configured; rejecting webhook")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="whatsapp not configured")

    signature = request.headers.get("x-hub-signature-256", "")
    if not verify_meta_hmac(raw_body, signature, settings.whatsapp_app_secret):
        logger.warning("Rejected WhatsApp webhook with invalid signature")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid signature")

    payload = json.loads(raw_body)
    messages = parse_inbound_messages(payload)

    if messages:
        redis_client = get_redis()
        for message in messages:
            # Each message gets its own claim + session + commit, THEN
            # any Celery enqueue -- never batched across messages. Found
            # necessary on re-review: `_handle_inbound_message` commits a
            # DB write (mark_confirmed/mark_cancelled) and then enqueues
            # a real Celery task (send_order_state_ack, possibly
            # generate_waybill_for_order) for the *same* message -- if
            # multiple messages shared one session and one commit at the
            # end of the loop, an earlier message's enqueue could
            # already have fired for real before a later message's
            # failure rolled the whole shared transaction back, leaving
            # a customer's WhatsApp ack referencing a DB state
            # ("confirmed") that was never actually committed, and Meta's
            # retry of the whole delivery would then enqueue a *second*,
            # duplicate ack for the same message. Same "commit before
            # enqueue, one unit of work per delivery" shape as the
            # Shopify webhooks -- here, "one unit of work" is one
            # message, since a single WhatsApp webhook POST can
            # legitimately batch more than one distinct message.
            if message.message_id is not None:
                is_new = await _claim_or_503(redis_client, message.message_id, namespace="whatsapp:inbound")
                if not is_new:
                    logger.info("Dropped duplicate WhatsApp message delivery %s", message.message_id)
                    continue

            try:
                async with get_sessionmaker()() as session:
                    reply_to_enqueue = await _handle_inbound_message(session, message, settings=settings)
                    await session.commit()

                # Only reachable once the DB write above is durably
                # committed -- see _handle_inbound_message's docstring
                # for why this must not happen any earlier.
                if reply_to_enqueue is not None:
                    if reply_to_enqueue.action in (ReplyAction.CONFIRM_ORDER.value, ReplyAction.CANCEL_ORDER.value):
                        _enqueue_reply_tasks(reply_to_enqueue.order_id, reply_to_enqueue.action)
                    elif reply_to_enqueue.conversation_message_log_id is not None:
                        _enqueue_conversation_reply_task(
                            reply_to_enqueue.order_id,
                            reply_to_enqueue.conversation_message_log_id,
                            reply_to_enqueue.conversation_inbound_text,
                        )
            except Exception:
                # Nothing from this message was durably committed or
                # (successfully) enqueued -- release its claim so Meta's
                # retry of this exact delivery reprocesses it for real
                # instead of dropping it as a duplicate of an attempt
                # that never actually completed. Same reasoning as the
                # Shopify webhooks' release-on-failure path. A message
                # earlier in this same batch that already succeeded is
                # unaffected -- its own claim/commit/enqueue already
                # happened as an independent unit of work.
                if message.message_id is not None:
                    await release_webhook_delivery(redis_client, message.message_id, namespace="whatsapp:inbound")
                logger.error(
                    "WhatsApp webhook processing failed for message_id=%s", message.message_id, exc_info=True
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="temporarily unavailable"
                ) from None

    logger.info("Accepted WhatsApp webhook payload (%d inbound message(s))", len(messages))
    return {"status": "accepted"}
