"""
P0.4 [CRITICAL] / Day 1: on-demand data subject request (DSR)
fulfillment orchestration -- combines the pure decision logic in
app.services.data_subject_requests with real repository calls across
both Order and WhatsAppMessageLog data.

Deliberately not pure logic like its sibling services/ modules (it
does real I/O) -- this is request orchestration, the same shape as a
Celery task's async entrypoint, just invoked on-demand via
scripts/process_data_subject_request.py instead of on a schedule or a
webhook. Kept out of app/tasks/ because it isn't a Celery task (no
broker involvement, runs synchronously in whatever process invokes it)
and out of app/repositories/ because it makes a real decision
(erase vs. refuse), not just persistence.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories import order_repo, whatsapp_repo
from app.services.data_subject_requests import OrderErasureOutcome, decide_order_erasure
from app.services.fraud import normalize_pakistani_phone


@dataclass(frozen=True)
class ErasureRequestResult:
    normalized_phone: str
    order_outcomes: list[OrderErasureOutcome]
    whatsapp_messages_deleted: int

    @property
    def any_orders_refused(self) -> bool:
        return any(not outcome.erased for outcome in self.order_outcomes)


async def fulfill_erasure_request(session: AsyncSession, *, phone: str) -> ErasureRequestResult:
    """
    Erases every eligible Order's PII and every WhatsApp transcript
    message for the person matching `phone`. An order still in an
    active status is refused (not silently skipped) with a reason --
    the caller (scripts/process_data_subject_request.py) is responsible
    for surfacing that to whoever is handling the request, since it
    means genuine manual follow-up is needed once that order resolves.
    """
    normalized_phone = normalize_pakistani_phone(phone)

    orders = await order_repo.find_by_normalized_phone(session, normalized_phone=normalized_phone)
    outcomes: list[OrderErasureOutcome] = []
    for order in orders:
        outcome = decide_order_erasure(order_id=order.id, shopify_order_id=order.shopify_order_id, status=order.status)
        outcomes.append(outcome)
        if outcome.erased:
            await order_repo.erase_order_pii_now(session, order)

    messages_deleted = await whatsapp_repo.delete_by_normalized_phone(session, normalized_phone=normalized_phone)

    return ErasureRequestResult(
        normalized_phone=normalized_phone,
        order_outcomes=outcomes,
        whatsapp_messages_deleted=messages_deleted,
    )


def _order_to_export_dict(order) -> dict:
    return {
        "order_id": order.id,
        "shopify_order_id": order.shopify_order_id,
        "market": order.market.value,
        "status": order.status.value,
        "customer_phone": order.customer_phone,
        "address_line": order.address_line,
        "subtotal": str(order.subtotal),
        "currency": order.currency,
        "created_at": order.created_at.isoformat(),
    }


def _message_to_export_dict(message) -> dict:
    return {
        "message_id": message.id,
        "order_id": message.order_id,
        "direction": message.direction.value,
        "body": message.body,
        "created_at": message.created_at.isoformat(),
    }


async def fulfill_export_request(session: AsyncSession, *, phone: str) -> dict:
    """
    Data access/portability half of a DSR -- returns every Order and
    WhatsApp transcript message matching `phone` as a JSON-serializable
    dict, no erasure. Includes already-redacted rows as-is (they show
    `"[REDACTED]"`, not the real value, since that value no longer exists).
    """
    normalized_phone = normalize_pakistani_phone(phone)

    orders = await order_repo.find_by_normalized_phone(session, normalized_phone=normalized_phone)
    messages = await whatsapp_repo.find_by_normalized_phone(session, normalized_phone=normalized_phone)

    return {
        "normalized_phone": normalized_phone,
        "orders": [_order_to_export_dict(o) for o in orders],
        "whatsapp_messages": [_message_to_export_dict(m) for m in messages],
    }
