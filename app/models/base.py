from __future__ import annotations

import enum
from datetime import datetime

from sqlalchemy import DateTime, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def enum_values(enum_cls: type[enum.Enum]) -> list[str]:
    """
    Pass as `values_callable` to every `sqlalchemy.Enum(SomeStrEnum, ...)`
    column in this codebase. Without it, SQLAlchemy stores the Python
    member *name* (e.g. "PAKISTAN_DOMESTIC") in the database, but every
    Postgres enum type in our migrations is created with the lowercase
    `.value` labels (e.g. 'pakistan_domestic') to match what the rest of
    the app (Pydantic schemas, JSON responses) reads and writes -- so the
    two silently diverge and every insert/update fails with
    `invalid input value for enum ...` unless this is set.
    """
    return [member.value for member in enum_cls]


class TimestampMixin:
    # `nullable=False` stated explicitly (matching the `Mapped[datetime]`
    # -- not `datetime | None` -- annotation's already-implied NOT NULL)
    # rather than left implicit: migrations 0001-0008 all created these
    # columns nullable=True, a drift from this model that `alembic check`
    # caught and migration 0009 fixed -- explicit here so the same drift
    # can't quietly reappear.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
