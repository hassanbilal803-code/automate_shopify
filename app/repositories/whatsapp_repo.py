"""Day 13/14: WhatsApp transcript persistence -- session-window source of truth, HITL flag, retention purge target."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import Order, OrderStatus
from app.models.whatsapp_message import MessageDirection, WhatsAppMessageLog
from app.services.fraud import normalize_pakistani_phone


async def log_message(
    session: AsyncSession,
    *,
    phone: str,
    direction: MessageDirection,
    body: str,
    order_id: int | None = None,
    template_name: str | None = None,
    confidence: float | None = None,
    routed_to_human: bool = False,
) -> WhatsAppMessageLog:
    entry = WhatsAppMessageLog(
        order_id=order_id,
        phone=phone,
        direction=direction,
        body=body,
        template_name=template_name,
        confidence=confidence,
        routed_to_human=routed_to_human,
    )
    session.add(entry)
    await session.flush()
    return entry


async def get_by_id(session: AsyncSession, message_log_id: int) -> WhatsAppMessageLog | None:
    return await session.get(WhatsAppMessageLog, message_log_id)


async def mark_ai_answered(session: AsyncSession, message_log: WhatsAppMessageLog) -> None:
    """
    Module 7 extension (AI conversation responder): the AI successfully
    answered this specific inbound message -- flips `routed_to_human`
    back to False on this row so it naturally drops out of
    list_pending_human_review's queue (a human no longer needs to look
    at it), and records that it was AI-answered for dashboard visibility.
    """
    message_log.routed_to_human = False
    message_log.answered_by_ai = True
    await session.flush()


async def count_recent_messages_by_direction(session: AsyncSession, *, since: datetime) -> dict[str, int]:
    """Day 30 [HARDENING] dashboard extension: inbound/outbound WhatsApp activity in a recent window."""
    stmt = select(WhatsAppMessageLog.direction, func.count()).where(
        WhatsAppMessageLog.created_at >= since
    ).group_by(WhatsAppMessageLog.direction)
    result = await session.execute(stmt)
    return {direction.value: count for direction, count in result.all()}


async def count_recent_routed_to_human(session: AsyncSession, *, since: datetime) -> int:
    """Day 14 [HIGH] dashboard extension: how many recent inbound messages fell below the confidence threshold and needed a human."""
    stmt = select(func.count()).select_from(WhatsAppMessageLog).where(
        WhatsAppMessageLog.created_at >= since, WhatsAppMessageLog.routed_to_human.is_(True)
    )
    result = await session.execute(stmt)
    return result.scalar_one()


async def count_recent_ai_answered(session: AsyncSession, *, since: datetime) -> int:
    """Module 7 extension dashboard visibility: how many recent inbound messages the AI conversation responder answered without a human."""
    stmt = select(func.count()).select_from(WhatsAppMessageLog).where(
        WhatsAppMessageLog.created_at >= since, WhatsAppMessageLog.answered_by_ai.is_(True)
    )
    result = await session.execute(stmt)
    return result.scalar_one()


async def purge_expired_messages(session: AsyncSession, *, retention_days: int) -> int:
    """
    Day 14 [HIGH] / P0.4: a real deletion timer for WhatsApp transcripts,
    not just a published retention policy. Returns the number of rows
    deleted so the scheduled task can log it for an auditable trail of
    what was purged and when.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    result = await session.execute(delete(WhatsAppMessageLog).where(WhatsAppMessageLog.created_at < cutoff))
    await session.flush()
    return result.rowcount or 0


async def list_pending_human_review(session: AsyncSession, *, limit: int = 100) -> list[WhatsAppMessageLog]:
    """
    Day 14 [HIGH]: the "(not yet built) human support dashboard" the
    WhatsAppMessageLog model's own docstring flagged -- a human needs
    somewhere to actually see the messages `routed_to_human` was set on.

    Scoped to the order's *current* status rather than a separate
    "resolved" flag on the log row: once the order is no longer
    PENDING_CONFIRMATION (confirmed/cancelled/held, whether via a human
    resolving it through this same queue or the automated path catching
    up), it's no longer something a human needs to act on -- same
    "derive pending-ness from state, don't invent a second flag that can
    drift out of sync with it" reasoning as product_repo.list_pending_review
    keying off Product.status alone.
    """
    stmt = (
        select(WhatsAppMessageLog)
        .join(Order, WhatsAppMessageLog.order_id == Order.id)
        .where(
            WhatsAppMessageLog.routed_to_human.is_(True),
            Order.status == OrderStatus.PENDING_CONFIRMATION,
        )
        .order_by(WhatsAppMessageLog.created_at.asc())
        .limit(limit)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def find_by_normalized_phone(session: AsyncSession, *, normalized_phone: str) -> list[WhatsAppMessageLog]:
    """
    P0.4 [CRITICAL] / Day 1: backs on-demand data subject requests (see
    app.services.dsr_orchestration). `phone` is stored in whatever
    format the message arrived in (Meta's inbound sender format, or
    whatever the outbound send call used) -- normalizing both sides for
    comparison, same reasoning as order_repo.get_pending_confirmation_by_phone.
    """
    result = await session.execute(select(WhatsAppMessageLog))
    return [m for m in result.scalars() if normalize_pakistani_phone(m.phone) == normalized_phone]


async def delete_by_normalized_phone(session: AsyncSession, *, normalized_phone: str) -> int:
    """
    P0.4 [CRITICAL] / Day 1: unconditional deletion of every transcript
    message for a data subject request -- unlike Order data, a chat
    transcript's content has no ongoing fulfillment purpose once
    written, so a DSR erasure request doesn't need the "still active"
    carve-out order_repo.erase_order_pii_now's caller applies. Deletes
    rather than scrubs, matching purge_expired_messages' own style for
    the same table.
    """
    matching = await find_by_normalized_phone(session, normalized_phone=normalized_phone)
    if not matching:
        return 0
    ids = [m.id for m in matching]
    result = await session.execute(delete(WhatsAppMessageLog).where(WhatsAppMessageLog.id.in_(ids)))
    await session.flush()
    return result.rowcount or 0
