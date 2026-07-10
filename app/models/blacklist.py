"""Day 12: persistent RTO-linked phone blacklist backing check_rto_blacklist()."""
from __future__ import annotations

from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class RTOBlacklistEntry(Base, TimestampMixin):
    __tablename__ = "rto_blacklist_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Stored pre-normalized via normalize_pakistani_phone() so lookups
    # never depend on the caller normalizing consistently.
    normalized_phone: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    reason: Mapped[str] = mapped_column(String(255))
    rto_count: Mapped[int] = mapped_column(default=1)
