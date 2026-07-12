"""
Module 7 extension (AI conversation responder): Celery task attempting a
AI-generated reply to an inbound WhatsApp message the deterministic
state machine (app.services.whatsapp_state_machine) routed to a human
because it wasn't a clear confirm/cancel. Enqueued from
app.webhooks.whatsapp._enqueue_conversation_reply_task, right after the
inbound message is durably logged with `routed_to_human=True`.

Deliberately has no rewrite loop (unlike Day 18's ad copy task): the
Day 14 human-review queue is *already* the fallback for this entire
feature, so any failure here (refused, errored, the AI provider wasn't confident,
or the reply tripped the compliance filter) just falls through to that
pre-existing queue exactly as if this feature never ran, rather than
retrying to avoid delaying the customer further. `routed_to_human` was
already set True by the webhook handler before this task ever runs --
this task only ever flips it back to False on success
(whatsapp_repo.mark_ai_answered), never sets it.

Same fresh-engine-per-task pattern as every other Celery task in this
codebase -- see app.tasks.product_pipeline's module docstring for why.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.ai.conversation_client import ConversationError, ConversationRefused, generate_conversation_reply
from app.ai.spend_tracker import AISpendCapExceeded
from app.core.celery_app import celery_app
from app.core.config import get_settings
from app.integrations.whatsapp_client import WhatsAppClient, WhatsAppClientError
from app.models.guardrail_alert import AlertSeverity
from app.models.whatsapp_message import MessageDirection
from app.repositories import order_line_item_repo, order_repo, product_repo, whatsapp_repo
from app.services.alerting import record_guardrail_alert
from app.services.conversation_filter import check_conversation_reply_compliance
from app.services.whatsapp_state_machine import OutboundKind, decide_outbound_reply_kind

logger = logging.getLogger("tasks.conversation")


async def _gather_product_context(session: AsyncSession, order_id: int) -> tuple[list[str], list[str], list[dict]]:
    """
    Resolves the order's line items back to our own Product rows via
    `shopify_product_id` -- the same lookup Module 6's supplier-order
    automation needed, for the same reason: `OrderLineItem.source_product_id`
    is the real Shopify product ID Shopify reports on the order, which
    only matches `Product.shopify_product_id`, not `Product.source_product_id`
    for a discovery-sourced product. A line item whose product we can't
    resolve (never ingested, or ingested after this order was placed) is
    silently skipped -- its facts are just absent from the AI's context,
    same "don't fabricate what you don't have" convention as everywhere else.
    """
    line_items = await order_line_item_repo.get_line_items_for_order(session, order_id)
    product_titles: list[str] = []
    bullet_points: list[str] = []
    faqs: list[dict] = []
    for line_item in line_items:
        product = await product_repo.get_by_shopify_product_id(session, line_item.source_product_id)
        if product is None:
            continue
        if product.title:
            product_titles.append(product.title)
        bullet_points.extend(product.bullet_points or [])
        faqs.extend(product.faqs or [])
    return product_titles, bullet_points, faqs


async def _generate_conversation_reply_async(order_id: int, message_log_id: int, inbound_text: str) -> None:
    settings = get_settings()
    if not settings.whatsapp_ai_conversation_enabled:
        # Explicit opt-in, defaulted off -- see Settings.whatsapp_ai_conversation_enabled's docstring.
        logger.info("whatsapp_ai_conversation_enabled is False -- leaving order_id=%s routed to human", order_id)
        return

    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    redis_client = redis.from_url(settings.redis_url, decode_responses=True)

    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                order = await order_repo.get_by_id(session, order_id)
                message_log = await whatsapp_repo.get_by_id(session, message_log_id)
                if order is None or message_log is None:
                    logger.error(
                        "generate_conversation_reply: order_id=%s or message_log_id=%s not found",
                        order_id,
                        message_log_id,
                    )
                    return

                outbound_kind = decide_outbound_reply_kind(
                    order.last_customer_message_at, now=datetime.now(timezone.utc)
                )
                if outbound_kind == OutboundKind.TEMPLATE_REQUIRED:
                    # Same Meta 24h free-form constraint every other
                    # outbound send in this codebase respects -- no
                    # approved template exists for a conversational
                    # reply, so this falls through to the human queue
                    # rather than attempting a doomed send.
                    logger.info(
                        "order_id=%s outside 24h session window -- leaving routed to human", order_id
                    )
                    return

                product_titles, bullet_points, faqs = await _gather_product_context(session, order.id)

                try:
                    draft = await generate_conversation_reply(
                        order_status=order.status.value,
                        product_titles=product_titles,
                        bullet_points=bullet_points,
                        faqs=faqs,
                        customer_message=inbound_text,
                        redis_client=redis_client,
                        settings=settings,
                    )
                except AISpendCapExceeded as exc:
                    logger.info("order_id=%s conversation reply skipped: %s", order_id, exc)
                    return
                except ConversationRefused as exc:
                    logger.info("order_id=%s conversation reply refused: %s", order_id, exc)
                    return
                except ConversationError as exc:
                    logger.warning("order_id=%s conversation reply generation failed: %s", order_id, exc)
                    return

                if not draft.can_answer_confidently:
                    logger.info("order_id=%s AI provider was not confident -- leaving routed to human", order_id)
                    return

                compliance = check_conversation_reply_compliance(reply=draft.reply)
                if not compliance.passed:
                    await record_guardrail_alert(
                        name="whatsapp_ai_reply_blocked_by_filter",
                        severity=AlertSeverity.WARNING,
                        message=(
                            f"order_id={order_id}: AI conversation reply blocked by compliance filter "
                            f"(matched keyword: {compliance.matched_keyword!r}) -- left routed to human"
                        ),
                        session=session,
                        order_id=order_id,
                        matched_keyword=compliance.matched_keyword,
                    )
                    logger.warning(
                        "order_id=%s AI reply blocked by compliance filter (%s) -- leaving routed to human",
                        order_id,
                        compliance.matched_keyword,
                    )
                    return

                client = WhatsAppClient(settings)
                await client.send_text(phone=order.customer_phone, body=draft.reply)
                await whatsapp_repo.log_message(
                    session,
                    order_id=order.id,
                    phone=order.customer_phone,
                    direction=MessageDirection.OUTBOUND,
                    body=draft.reply,
                )
                await whatsapp_repo.mark_ai_answered(session, message_log)
                logger.info("order_id=%s AI conversation reply sent", order_id)
            finally:
                await session.commit()
    finally:
        await redis_client.aclose()
        await engine.dispose()


@celery_app.task(bind=True, max_retries=3, default_retry_delay=30)
def generate_conversation_reply_task(self, order_id: int, message_log_id: int, inbound_text: str) -> None:
    try:
        asyncio.run(_generate_conversation_reply_async(order_id, message_log_id, inbound_text))
    except WhatsAppClientError as exc:
        # Covers both transient failures and "not configured yet"
        # (BLOCKED-ON-HUMAN #9) -- retry rather than silently drop, same
        # philosophy as send_order_state_ack.
        raise self.retry(exc=exc)
