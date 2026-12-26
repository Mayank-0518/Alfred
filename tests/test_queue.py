from datetime import timedelta

from sqlalchemy import select, update

from app import db, worker
from app.db import Event
from app.errors import PermanentError
from app.ist import now_utc
from tests.conftest import make_user


async def add(source_id, user_id, kind="test", payload=None, run_after=None):
    async with db.session() as s, s.begin():
        return await worker.enqueue(s, source_id=source_id, kind=kind, user_id=user_id,
                                    payload=payload, run_after=run_after)


async def get(source_id) -> Event:
    async with db.session() as s:
        return (await s.execute(select(Event).where(Event.source_id == source_id))).scalar_one()


async def test_duplicate_source_id_is_ignored():
    u = await make_user()
    assert await add("tg:1", u.id) is True
    assert await add("tg:1", u.id) is False


async def test_one_running_event_per_user():
    a, b = await make_user(1), await make_user(2)
    await add("a1", a.id)
    await add("a2", a.id)
    await add("b1", b.id)
    first = await worker.claim()
    second = await worker.claim()
    assert (first.source_id, second.source_id) == ("a1", "b1")  # a2 waits for a1
    assert await worker.claim() is None
    await worker.mark_done(first.id)
    third = await worker.claim()
    assert third.source_id == "a2"


async def test_future_event_waits():
    u = await make_user()
    await add("later", u.id, run_after=now_utc() + timedelta(minutes=5))
    assert await worker.claim() is None


async def test_success_clears_payload():
    u = await make_user()
    seen = []

    async def handler(event):
        seen.append(event.payload)

    worker.HANDLERS["test"] = handler
    await add("x", u.id, payload={"text": "private words"})
    await worker.run_event(await worker.claim())
    e = await get("x")
    assert seen == [{"text": "private words"}]
    assert (e.status, e.payload) == ("done", None)


async def test_retries_then_fails_and_tells_user():
    u = await make_user()
    told = []

    async def boom(event):
        raise RuntimeError("nope")

    async def tell(event, key):
        told.append(key)

    worker.HANDLERS["test"] = boom
    worker.on_final_failure = tell
    await add("x", u.id)
    for attempt in range(1, worker.MAX_ATTEMPTS + 1):
        event = await worker.claim()
        assert event is not None and event.attempts == attempt
        await worker.run_event(event)
        e = await get("x")
        if attempt < worker.MAX_ATTEMPTS:
            assert e.status == "pending" and e.run_after > now_utc()
            async with db.session() as s, s.begin():  # skip the wait
                await s.execute(update(Event).where(Event.id == e.id)
                                .values(run_after=now_utc() - timedelta(seconds=1)))
    e = await get("x")
    assert (e.status, e.last_error) == ("failed", "RuntimeError")
    assert told == ["error.generic"]


async def test_permanent_error_is_not_retried():
    u = await make_user()
    told = []

    async def out_of_credits(event):
        raise PermanentError("402", user_message="service.paused")

    async def tell(event, key):
        told.append(key)

    worker.HANDLERS["test"] = out_of_credits
    worker.on_final_failure = tell
    await add("x", u.id)
    await worker.run_event(await worker.claim())
    assert (await get("x")).status == "failed"
    assert told == ["service.paused"]


async def test_unknown_kind_fails():
    u = await make_user()
    await add("x", u.id, kind="nobody-handles-this")
    await worker.run_event(await worker.claim())
    assert (await get("x")).status == "failed"


async def test_reset_running_after_restart():
    u = await make_user()
    await add("x", u.id)
    await worker.claim()
    assert await worker.reset_running() == 1
    assert (await get("x")).status == "pending"


def test_backoff_grows():
    assert [worker.backoff(n).total_seconds() for n in (1, 2, 3)] == [10, 30, 90]
