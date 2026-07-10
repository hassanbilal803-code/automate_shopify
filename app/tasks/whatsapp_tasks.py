"""
Day 13/14: Celery tasks for the WhatsApp send-side -- sending the
Confirm/Cancel template on a new opted-in COD order, and the scheduled
transcript retention purge.

Same fresh-engine-per-task pattern as app.tasks.product_pipeline: each
task creates its own SQLAlchemy engine rather than reusing the FastAPI
process's lru_cache'd singleton, which is bound to a specific asyncio
event loop that a Celery worker's per-task asyncio.run() call doesn't
share. See that module's docstring for the full explanation.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.celery_app import celery_app
from app.core.config import get_settings
from app.integrations.whatsapp_client import WhatsAppClient, WhatsAppClientError
from app.models.guardrail_alert import AlertSeverity
from app.models.order import OrderStatus
from app.models.whatsapp_message import MessageDirection
from app.repositories import order_repo, whatsapp_repo
from app.services.alerting import record_guardrail_alert
from app.services.whatsapp_state_machine import OutboundKind, ReplyAction, decide_outbound_reply_kind

logger = logging.getLogger("tasks.whatsapp")

_ACK_TEXT = {
    ReplyAction.CONFIRM_ORDER: "Thank you! Your order {order_id} has been confirmed and will be shipped soon.",
    ReplyAction.CANCEL_ORDER: "Your order {order_id} has been cancelled as requested.",
}


async def _send_order_confirmation_template_async(order_id: int) -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)

    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                order = await order_repo.get_by_id(session, order_id)
                if order is None:
                    logger.error("send_order_confirmation_template: order_id=%s not found", order_id)
                    return

                if not order.whatsapp_opt_in:
                    logger.info("order_id=%s has no WhatsApp opt-in -- skipping template send", order_id)
                    return
                if order.status != OrderStatus.PENDING_CONFIRMATION:
                    logger.info(
                        "order_id=%s is %s, not pending_confirmation -- skipping template send",
                        order_id,
                        order.status.value,
                    )
                    return

                client = WhatsAppClient(settings)
                await client.send_confirmation_template(
                    phone=order.customer_phone,
                    order_id=order.shopify_order_id,
                    subtotal=str(order.subtotal),
                    currency=order.currency,
                )
                await whatsapp_repo.log_message(
                    session,
                    order_id=order.id,
                    phone=order.customer_phone,
                    direction=MessageDirection.OUTBOUND,
                    body=f"[template:{settings.whatsapp_confirm_template_name}] order {order.shopify_order_id}",
                    template_name=settings.whatsapp_confirm_template_name,
                )
                logger.info("order_id=%s confirmation template sent", order_id)
            finally:
                # See app.tasks.product_pipeline._process_product_created_async
                # for why this commit is required (AsyncSession does not
                # commit on a clean context-manager exit).
                await session.commit()
    finally:
        await engine.dispose()


@celery_app.task(bind=True, max_retries=5, default_retry_delay=60)
def send_order_confirmation_template(self, order_id: int) -> None:
    try:
        asyncio.run(_send_order_confirmation_template_async(order_id))
    except WhatsAppClientError as exc:
        # Covers both transient failures (rate limit, 5xx) and "not
        # configured yet" (BLOCKED-ON-HUMAN #9) -- same philosophy as the
        # Claude enrichment client: retry rather than silently drop, so a
        # human plugging in real credentials later doesn't require replaying
        # lost work, but don't retry forever (bounded by max_retries).
        raise self.retry(exc=exc)


async def _send_order_state_ack_async(order_id: int, action: str) -> None:
    """
    Day 13/14: sends the free-form acknowledgement after the inbound
    webhook has already updated the order's status. Split into its own
    task (rather than sent inline from the webhook handler) so a slow or
    failing WhatsApp API call can't hold up Shopify's -- sorry, Meta's --
    expected fast 2xx, and so a transient failure here is retried without
    re-processing the inbound message that triggered it.
    """
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                order = await order_repo.get_by_id(session, order_id)
                if order is None:
                    logger.error("send_order_state_ack: order_id=%s not found", order_id)
                    return

                template = _ACK_TEXT.get(ReplyAction(action))
                if template is None:
                    logger.error("send_order_state_ack: unrecognized action %s", action)
                    return
                body = template.format(order_id=order.shopify_order_id)

                # Day 13 [CRITICAL]: Meta rejects free-form replies sent
                # more than 24h after the customer's last inbound message
                # -- this ack is normally sent within minutes of the
                # inbound reply that triggered it, but a long Celery
                # retry storm or extended worker downtime could still
                # push the actual send past that window. There is no
                # Meta-approved template for a state-change ack (only
                # the initial order_confirmation_cod template is
                # approved), so TEMPLATE_REQUIRED has no fallback send to
                # attempt here -- the honest thing to do is alert a human
                # rather than attempt a doomed free-text send that would
                # just retry and fail identically every time.
                outbound_kind = decide_outbound_reply_kind(
                    order.last_customer_message_at, now=datetime.now(timezone.utc)
                )
                if outbound_kind == OutboundKind.TEMPLATE_REQUIRED:
                    await record_guardrail_alert(
                        name="whatsapp_ack_outside_session_window",
                        severity=AlertSeverity.WARNING,
                        message=(
                            f"order_id={order_id} state-change ack ({action}) could not be sent as "
                            "free text -- outside Meta's 24h session window and no approved fallback "
                            "template exists for this message"
                        ),
                        session=session,
                        order_id=order_id,
                        action=action,
                    )
                    logger.warning(
                        "order_id=%s ack (%s) skipped -- outside 24h session window, no fallback template",
                        order_id,
                        action,
                    )
                    return

                client = WhatsAppClient(settings)
                await client.send_text(phone=order.customer_phone, body=body)
                await whatsapp_repo.log_message(
                    session,
                    order_id=order.id,
                    phone=order.customer_phone,
                    direction=MessageDirection.OUTBOUND,
                    body=body,
                )
                logger.info("order_id=%s state-change ack sent (%s)", order_id, action)
            finally:
                await session.commit()
    finally:
        await engine.dispose()


@celery_app.task(bind=True, max_retries=5, default_retry_delay=60)
def send_order_state_ack(self, order_id: int, action: str) -> None:
    try:
        asyncio.run(_send_order_state_ack_async(order_id, action))
    except WhatsAppClientError as exc:
        raise self.retry(exc=exc)


async def resolve_human_reviewed_order_async(order_id: int, *, action: str) -> str:
    """
    Day 14 [HIGH]: the human-resolution counterpart to
    `app.webhooks.whatsapp._handle_inbound_message`'s automated confirm/
    cancel path. A reply below the confidence threshold is flagged
    `routed_to_human` and never auto-acted on (see
    `app.repositories.whatsapp_repo.list_pending_human_review` -- the
    queue this resolves against); once a human has actually determined
    the customer's intent (by phone, or by reading the flagged message
    themselves), this fires the exact same downstream effects the
    automated path would have: the ack send (still gated by the Day 13
    session window) and, on confirm, Day 22's waybill booking.
    """
    reply_action = ReplyAction(action)
    if reply_action not in (ReplyAction.CONFIRM_ORDER, ReplyAction.CANCEL_ORDER):
        raise ValueError(f"unsupported resolution action: {action!r} -- must be confirm_order or cancel_order")

    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                order = await order_repo.get_by_id(session, order_id)
                if order is None:
                    return f"order_id={order_id} not found"
                if order.status != OrderStatus.PENDING_CONFIRMATION:
                    return (
                        f"order_id={order_id} is {order.status.value}, not pending_confirmation "
                        "-- nothing to resolve"
                    )

                if reply_action == ReplyAction.CONFIRM_ORDER:
                    await order_repo.mark_confirmed(session, order)
                else:
                    await order_repo.mark_cancelled(session, order)
            finally:
                await session.commit()
    finally:
        await engine.dispose()

    send_order_state_ack.delay(order_id, reply_action.value)

    if reply_action == ReplyAction.CONFIRM_ORDER:
        from app.tasks.courier_tasks import generate_waybill_for_order

        generate_waybill_for_order.delay(order_id)

        # Module 6 extension: this is the Day 14 HITL confirm path,
        # parallel to app.webhooks.whatsapp._enqueue_reply_tasks's
        # automated one -- both must enqueue supplier order placement on
        # confirmation, not just the automated path.
        from app.tasks.supplier_order_tasks import place_supplier_orders_for_order

        place_supplier_orders_for_order.delay(order_id)

    return f"order_id={order_id} resolved as {reply_action.value} by human review"


async def _purge_expired_whatsapp_transcripts_async() -> int:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                deleted = await whatsapp_repo.purge_expired_messages(
                    session, retention_days=settings.whatsapp_transcript_retention_days
                )
            finally:
                await session.commit()
        return deleted
    finally:
        await engine.dispose()


@celery_app.task
def purge_expired_whatsapp_transcripts() -> int:
    """Day 14 [HIGH] / P0.4: scheduled via Celery beat -- see app/core/celery_app.py's beat_schedule."""
    deleted = asyncio.run(_purge_expired_whatsapp_transcripts_async())
    logger.info("purged %d expired WhatsApp transcript rows", deleted)
    return deleted
