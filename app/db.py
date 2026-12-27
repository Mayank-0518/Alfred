"""Tables and database sessions. The schema is documented in docs/design.md §3.

Changes to these tables go through the Foundation owner, with an Alembic migration.
"""

from datetime import date, datetime
from datetime import time as dtime
from functools import lru_cache
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Text,
    Time,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.config import get_settings


class Base(DeclarativeBase):
    pass


def _pk() -> Mapped[int]:
    return mapped_column(BigInteger, Identity(always=True), primary_key=True)


def _created() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


def _user_fk() -> Mapped[int]:
    return mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = _pk()
    tg_user_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    tg_chat_id: Mapped[int] = mapped_column(BigInteger)
    first_name: Mapped[str | None] = mapped_column(Text)
    lang: Mapped[str] = mapped_column(Text, server_default="en-IN")
    script: Mapped[str] = mapped_column(Text, server_default="Latn")
    area: Mapped[str | None] = mapped_column(Text)
    plan_time: Mapped[dtime] = mapped_column(Time, server_default="08:00")
    plan_enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    last_plan_date: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PlannerSession(Base):
    __tablename__ = "planner_sessions"
    __table_args__ = (UniqueConstraint("user_id", "local_date"),)

    id: Mapped[int] = _pk()
    user_id: Mapped[int] = _user_fk()
    local_date: Mapped[date] = mapped_column(Date)
    sarvam_session_id: Mapped[str] = mapped_column(Text, unique=True)
    agent_version: Mapped[int | None] = mapped_column(Integer)
    clarify_request_id: Mapped[str | None] = mapped_column(Text)
    clarify_questions: Mapped[Any | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _created()


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        Index("events_ready", "run_after", "id", postgresql_where=text("status = 'pending'")),
        Index("events_running_user", "user_id", postgresql_where=text("status = 'running'")),
    )

    id: Mapped[int] = _pk()
    user_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    source_id: Mapped[str] = mapped_column(Text, unique=True)
    kind: Mapped[str] = mapped_column(Text)
    payload: Mapped[Any | None] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Place(Base):
    __tablename__ = "places"

    place_id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    address: Mapped[str | None] = mapped_column(Text)
    phone_e164: Mapped[str | None] = mapped_column(Text)
    rating: Mapped[float | None] = mapped_column(Float)
    rating_count: Mapped[int | None] = mapped_column(Integer)
    price_level: Mapped[str | None] = mapped_column(Text)
    price_min: Mapped[int | None] = mapped_column(Integer)
    price_max: Mapped[int | None] = mapped_column(Integer)
    hours: Mapped[Any | None] = mapped_column(JSONB)
    utc_offset_min: Mapped[int | None] = mapped_column(Integer)
    maps_url: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Search(Base):
    __tablename__ = "searches"

    id: Mapped[int] = _pk()
    user_id: Mapped[int] = _user_fk()
    query: Mapped[Any] = mapped_column(JSONB)
    place_ids: Mapped[list[str]] = mapped_column(ARRAY(Text))
    created_at: Mapped[datetime] = _created()


BOOKING_STATES = (
    "proposed", "approved", "calling", "confirmed", "declined", "unclear",
    "not_reached", "not_called", "cancelled", "expired",
    "alternative",  # the place offered another slot (offered_date/offered_time); the user may call back
    "answered",  # an inquiry call got its answer
)
# cancel/reschedule: a call about original_booking_id; inquire: a question, nothing is booked
BOOKING_KINDS = ("book", "cancel", "reschedule", "inquire")


class Booking(Base):
    __tablename__ = "bookings"
    __table_args__ = (
        CheckConstraint("party_size BETWEEN 1 AND 20", name="party_size_range"),
        CheckConstraint(f"state IN {BOOKING_STATES}", name="booking_state"),
        CheckConstraint(f"kind IN {BOOKING_KINDS}", name="booking_kind"),
        Index("bookings_user_state", "user_id", "state"),
    )

    id: Mapped[int] = _pk()
    user_id: Mapped[int] = _user_fk()
    kind: Mapped[str] = mapped_column(Text, default="book", server_default="book")
    original_booking_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("bookings.id", ondelete="SET NULL")
    )
    # A call back about an alternative slot that `callback_of_id`'s call was offered.
    callback_of_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("bookings.id", ondelete="SET NULL")
    )
    place_id: Mapped[str] = mapped_column(Text, ForeignKey("places.place_id"))
    service: Mapped[str | None] = mapped_column(Text)  # spoken English, e.g. "a haircut"; None = a table
    party_size: Mapped[int | None] = mapped_column(Integer)
    local_date: Mapped[date] = mapped_column(Date)
    time: Mapped[dtime] = mapped_column(Time)
    fallback_time: Mapped[dtime | None] = mapped_column(Time)
    customer_name: Mapped[str] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    question: Mapped[str | None] = mapped_column(Text)
    answer: Mapped[str | None] = mapped_column(Text)
    reference: Mapped[str | None] = mapped_column(Text)
    offered_date: Mapped[date | None] = mapped_column(Date)
    offered_time: Mapped[dtime | None] = mapped_column(Time)
    state: Mapped[str] = mapped_column(Text, server_default="proposed")
    state_reason: Mapped[str | None] = mapped_column(Text)
    approval_msg_id: Mapped[int | None] = mapped_column(BigInteger)
    proposed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_via: Mapped[str | None] = mapped_column(Text)
    approval_p: Mapped[float | None] = mapped_column(Float)
    call_token: Mapped[str | None] = mapped_column(Text, unique=True)
    attempt_id: Mapped[str | None] = mapped_column(Text, unique=True)
    dialled_number: Mapped[str | None] = mapped_column(Text)
    call_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    call_status: Mapped[str | None] = mapped_column(Text)
    call_duration_s: Mapped[float | None] = mapped_column(Float)
    interaction_id: Mapped[str | None] = mapped_column(Text)
    agent_outcome: Mapped[str | None] = mapped_column(Text)
    agent_time: Mapped[str | None] = mapped_column(Text)
    prism_confirmed_p: Mapped[float | None] = mapped_column(Float)
    prism_time_p: Mapped[float | None] = mapped_column(Float)
    result_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    plan_item_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("plan_items.id", ondelete="SET NULL", use_alter=True)
    )
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PlanItem(Base):
    __tablename__ = "plan_items"
    __table_args__ = (Index("plan_items_user_time", "user_id", "starts_at"),)

    id: Mapped[int] = _pk()
    user_id: Mapped[int] = _user_fk()
    title: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text, server_default="other")
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    place_id: Mapped[str | None] = mapped_column(Text, ForeignKey("places.place_id", ondelete="SET NULL"))
    place_name: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="planned")
    booking_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("bookings.id", ondelete="SET NULL")
    )
    source: Mapped[str] = mapped_column(Text, server_default="planner")
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Translation(Base):
    __tablename__ = "translations"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    lang: Mapped[str] = mapped_column(Text, primary_key=True)
    script: Mapped[str] = mapped_column(Text, primary_key=True)
    text: Mapped[str] = mapped_column(Text)


class UsageDaily(Base):
    __tablename__ = "usage_daily"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    count: Mapped[int] = mapped_column(Integer, server_default="0")


# --- engine and sessions -------------------------------------------------------------------------


@lru_cache
def engine() -> AsyncEngine:
    return create_async_engine(
        # hide_parameters: DB errors must not log message text, transcripts or phone numbers.
        get_settings().database_url, pool_pre_ping=True, pool_size=10, hide_parameters=True
    )


@lru_cache
def _sessionmaker() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine(), expire_on_commit=False)


def session() -> AsyncSession:
    """`async with session() as s, s.begin(): ...` commits on success, rolls back on error."""
    return _sessionmaker()()


async def bump_usage(s: AsyncSession, user_id: int, day: date, kind: str, amount: int = 1) -> int:
    """Add to a user's daily counter and return the new total."""
    stmt = (
        insert(UsageDaily)
        .values(user_id=user_id, day=day, kind=kind, count=amount)
        .on_conflict_do_update(
            index_elements=["user_id", "day", "kind"], set_={"count": UsageDaily.count + amount}
        )
        .returning(UsageDaily.count)
    )
    return (await s.execute(stmt)).scalar_one()
