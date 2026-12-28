"""The event queue, its dispatcher and the clock loop (docs/design.md §4).

Routes only insert events; everything else happens here. A user never has two events running at once,
because a Sarvam planner session runs one turn at a time.
"""

import asyncio
import logging
import time as _time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app import db
from app.config import get_settings
from app.db import Booking, Event, PlannerSession, Search, UsageDaily, User
from app.errors import PermanentError
from app.ist import now_ist, now_utc

log = logging.getLogger("worker")

MAX_ATTEMPTS = 3
Handler = Callable[[Event], Awaitable[None]]

# Filled by app.handlers.register(); kind -> coroutine taking the claimed Event.
HANDLERS: dict[str, Handler] = {}

# Called with the event after its last failed attempt, to tell the user. Set by app.handlers.
on_final_failure: Callable[[Event, str], Awaitable[None]] | None = None

_wake = asyncio.Event()


def wake() -> None:
    """Tell the dispatcher new work is waiting (the routes run in the same process)."""
    _wake.set()


# --- queue operations ----------------------------------------------------------------------------


async def enqueue(
    s: AsyncSession,
    *,
    source_id: str,
    kind: str,
    user_id: int | None,
    payload: Any = None,
    run_after: datetime | None = None,
) -> bool:
    """Insert an event; returns False if one with this source_id already exists."""
    values = {"source_id": source_id, "kind": kind, "user_id": user_id, "payload": payload}
    if run_after is not None:
        values["run_after"] = run_after
    stmt = insert(Event).values(**values).on_conflict_do_nothing(index_elements=["source_id"])
    inserted = (await s.execute(stmt.returning(Event.id))).scalar_one_or_none() is not None
    if inserted and (run_after is None or run_after <= now_utc()):
        wake()
    return inserted


# shortcut: the NOT EXISTS check is only race-free with one dispatcher per database;
# with several containers add pg_try_advisory_xact_lock(user_id) to the claim.
_CLAIM = text("""
UPDATE events SET status = 'running', locked_at = now(), attempts = attempts + 1
WHERE id = (
  SELECT e.id FROM events e
  WHERE e.status = 'pending' AND e.run_after <= now()
    AND (e.user_id IS NULL OR NOT EXISTS (
         SELECT 1 FROM events r WHERE r.user_id = e.user_id AND r.status = 'running'))
  ORDER BY e.id
  FOR UPDATE SKIP LOCKED
  LIMIT 1)
RETURNING id
""")


async def claim() -> Event | None:
    async with db.session() as s, s.begin():
        event_id = (await s.execute(_CLAIM)).scalar_one_or_none()
        if event_id is None:
            return None
        return await s.get(Event, event_id)


async def mark_done(event_id: int) -> None:
    async with db.session() as s, s.begin():
        # Clearing the payload drops message text and call transcripts once they are handled.
        await s.execute(
            update(Event)
            .where(Event.id == event_id)
            .values(status="done", done_at=func.now(), payload=None, last_error=None)
        )


async def mark_failed(event: Event, err: BaseException) -> bool:
    """Record a failure. Returns True if the event is finished for good (no more retries)."""
    final = isinstance(err, PermanentError) or event.attempts >= MAX_ATTEMPTS
    request_id = getattr(err, "request_id", None)
    summary = f"{type(err).__name__}" + (f" request_id={request_id}" if request_id else "")
    values: dict[str, Any] = {"last_error": summary[:500]}
    if final:
        values.update(status="failed", done_at=func.now(), payload=None)
    else:
        values.update(status="pending", run_after=now_utc() + backoff(event.attempts))
    async with db.session() as s, s.begin():
        await s.execute(update(Event).where(Event.id == event.id).values(**values))
    return final


def backoff(attempts: int) -> timedelta:
    """10 s, 30 s, 90 s ..."""
    return timedelta(seconds=10 * 3 ** max(attempts - 1, 0))


async def reset_running() -> int:
    """At startup, anything still running was interrupted by a restart (one container).
    An event that already used every attempt is failed instead: it may be what took the process down."""
    async with db.session() as s, s.begin():
        await s.execute(
            update(Event)
            .where(Event.status == "running", Event.attempts >= MAX_ATTEMPTS)
            .values(status="failed", done_at=func.now(), payload=None, last_error="interrupted")
        )
        res = await s.execute(
            update(Event).where(Event.status == "running").values(status="pending", locked_at=None)
        )
        return res.rowcount


# --- dispatcher ----------------------------------------------------------------------------------


async def run_event(event: Event) -> None:
    started = _time.monotonic()
    handler = HANDLERS.get(event.kind)
    try:
        if handler is None:
            raise PermanentError(f"no handler for {event.kind}")
        await handler(event)
    except Exception as err:  # noqa: BLE001 - every failure is recorded on the event
        final = await mark_failed(event, err)
        log.warning("event failed id=%s kind=%s attempt=%s final=%s error=%s",
                    event.id, event.kind, event.attempts, final, type(err).__name__)
        if final and on_final_failure is not None:
            key = err.user_message if isinstance(err, PermanentError) else "error.generic"
            try:
                await on_final_failure(event, key)
            except Exception:  # noqa: BLE001 - never let the apology crash the worker
                log.exception("could not tell the user about a failed event")
        return
    await mark_done(event.id)
    log.info("event done id=%s kind=%s ms=%d", event.id, event.kind, (_time.monotonic() - started) * 1000)


async def dispatcher(stop: asyncio.Event) -> None:
    slots = asyncio.Semaphore(get_settings().worker_concurrency)
    tasks: set[asyncio.Task] = set()
    while not stop.is_set():
        await slots.acquire()
        try:
            event = await claim()
        except Exception:  # noqa: BLE001 - database blips must not kill the loop
            log.exception("claim failed")
            event = None
        if event is None:
            slots.release()
            _wake.clear()
            try:
                await asyncio.wait_for(_wake.wait(), timeout=0.5)
            except TimeoutError:
                pass
            continue
        task = asyncio.create_task(run_event(event))
        tasks.add(task)
        task.add_done_callback(lambda t: (tasks.discard(t), slots.release()))
    if tasks:
        await asyncio.wait(tasks, timeout=30)


# --- clock loop ----------------------------------------------------------------------------------


async def enqueue_morning_plans() -> int:
    now = now_ist()
    today = now.date()
    async with db.session() as s, s.begin():
        users = (
            await s.execute(
                select(User.id).where(
                    User.plan_enabled,
                    User.plan_time <= now.time(),
                    User.last_plan_date.is_distinct_from(today),
                )
            )
        ).scalars().all()
        n = 0
        for uid in users:
            n += await enqueue(s, source_id=f"plan:{uid}:{today.isoformat()}", kind="morning_plan",
                               user_id=uid, payload={"date": today.isoformat()})
        return n


async def expire_proposals() -> int:
    async with db.session() as s, s.begin():
        res = await s.execute(
            update(Booking)
            # proposals waiting for a tap, and slots a place offered that the user never answered
            .where(Booking.state.in_(("proposed", "alternative")), Booking.expires_at < func.now())
            .values(state="expired")
        )
        return res.rowcount


# Deletes a Sarvam planner session; set by app.handlers so this module needs no Sarvam client.
delete_remote_session: Callable[[str], Awaitable[None]] | None = None


async def cleanup() -> None:
    now = now_utc()
    async with db.session() as s, s.begin():
        await s.execute(
            delete(Event).where(Event.status.in_(("done", "failed")), Event.done_at < now - timedelta(days=7))
        )
        await s.execute(delete(Search).where(Search.created_at < now - timedelta(hours=24)))
        await s.execute(
            delete(UsageDaily).where(UsageDaily.day < (now_ist() - timedelta(days=7)).date())
        )
        await s.execute(text("""
            DELETE FROM places p WHERE p.fetched_at < now() - interval '24 hours'
              AND NOT EXISTS (SELECT 1 FROM bookings b WHERE b.place_id = p.place_id)
        """))
        old = (
            await s.execute(
                delete(PlannerSession)
                .where(PlannerSession.local_date < (now_ist() - timedelta(days=7)).date())
                .returning(PlannerSession.sarvam_session_id)
            )
        ).scalars().all()
    if delete_remote_session is not None:
        for sid in old:
            try:
                await delete_remote_session(sid)
            except Exception:  # noqa: BLE001 - a leftover remote session is harmless
                log.warning("could not delete planner session %s", sid)


# More clock jobs, run every tick (reminders); set by app.handlers so this module imports no feature code.
clock_jobs: list[Callable[[], Awaitable[int]]] = []

# Sweep for bookings stuck in `calling` without an attempt_id (startup and clock); set by app.handlers.
sweep_stuck_calls: Callable[[], Awaitable[None]] | None = None


async def clock(stop: asyncio.Event, interval: float = 60.0) -> None:
    last_cleanup = 0.0
    while not stop.is_set():
        jobs = [enqueue_morning_plans, expire_proposals, *clock_jobs]
        if sweep_stuck_calls is not None:  # every tick, not only at startup: a quick restart is too early
            jobs.append(sweep_stuck_calls)
        for job in jobs:
            try:
                await job()
            except Exception:  # noqa: BLE001
                log.exception("clock job failed: %s", getattr(job, "__name__", job))
        if _time.monotonic() - last_cleanup > 3600:
            last_cleanup = _time.monotonic()
            try:
                await cleanup()
            except Exception:  # noqa: BLE001
                log.exception("cleanup failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


async def start_background(stop: asyncio.Event) -> list[asyncio.Task]:
    n = await reset_running()
    if n:
        log.info("reset %d interrupted events", n)
    if sweep_stuck_calls is not None:
        try:
            await sweep_stuck_calls()
        except Exception:  # noqa: BLE001
            log.exception("stuck call sweep failed")
    return [asyncio.create_task(dispatcher(stop)), asyncio.create_task(clock(stop))]

