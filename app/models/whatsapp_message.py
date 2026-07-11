"""
Day 13/14: the WhatsApp transcript log.

Three jobs, one table: (1) source of truth for whether we're inside Meta's
24-hour free-form session window (last inbound message's created_at),
(2) the HITL fallback record -- every inbound reply that fails the
confidence threshold is flagged `routed_to_human` here for the (not yet
built) human support dashboard to query, and (3) the retention target for
the Day 14 [HIGH] / P0.4 requirement that chat transcripts have a real
deletion timer, not just a policy page -- see
`app.repositories.whatsapp_repo.purge_expired_messages`.
"""
from __future__ import annotations

import enum
from datetime import datetime

from sqlalchemy import DateTime, Enum as SAEnum, Float, ForeignKey, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, enum_values


class MessageDirection(str, enum.Enum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"


class WhatsAppMessageLog(TimestampMixin, Base):
    __tablename__ = "whatsapp_message_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Overrides TimestampMixin's created_at to add index=True: the
    # migration that created this table (0003) deliberately indexed
    # created_at for purge_expired_messages' `WHERE created_at < cutoff`
    # range scan, but the model never declared it, so `alembic check`
    # saw a DB-only index and flagged it for removal on the next
    # autogenerate -- declaring it here keeps the model and the real
    # schema in agreement.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), nullable=True, index=True)
    phone: Mapped[str] = mapped_column(String(32), index=True)

    direction: Mapped[MessageDirection] = mapped_column(
        SAEnum(MessageDirection, name="whatsapp_message_direction", values_callable=enum_values)
    )
    body: Mapped[str] = mapped_column(Text())
    template_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Day 14: only set on inbound messages -- the state machine's
    # classifier confidence that this reply means confirm/cancel. Below
    # the configured threshold, `routed_to_human` is set instead of
    # auto-acting on the classification.
    confidence: Mapped[float | None] = mapped_column(Float(), nullable=True)
    routed_to_human: Mapped[bool] = mapped_column(default=False)
    # Module 7 extension (AI conversation responder): set True once
    # app.tasks.conversation_tasks.generate_conversation_reply
    # successfully answers this specific inbound message -- at which
    # point `routed_to_human` is flipped back to False on this same row
    # (see whatsapp_repo.mark_ai_answered), since a human no longer
    # needs to look at it. Kept as its own column rather than inferred
    # from an outbound row existing, so a human-sent reply to the same
    # order can't be mistaken for an AI one.
    answered_by_ai: Mapped[bool] = mapped_column(default=False)
