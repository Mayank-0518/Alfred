from datetime import time, timedelta

from sqlalchemy import select

from app import db, worker
from app.db import Booking, Event, Place
from app.ist import now_utc, today_ist
from tests.conftest import make_user


async def test_morning_plan_queued_once_per_day():
    due = await make_user(1, plan_time=time(0, 0))
    await make_user(2, plan_time=time(23, 59, 59))  # not due yet (unless the test runs at 23:59:59)
    await make_user(3, plan_time=time(0, 0), plan_enabled=False)
    await make_user(4, plan_time=time(0, 0), last_plan_date=today_ist())  # already sent
    assert await worker.enqueue_morning_plans() == 1
    assert await worker.enqueue_morning_plans() == 0
    async with db.session() as s:
        event = (await s.execute(select(Event))).scalar_one()
    assert (event.kind, event.user_id) == ("morning_plan", due.id)
    assert event.payload == {"date": today_ist().isoformat()}


async def test_old_proposals_expire():
    u = await make_user()
    async with db.session() as s, s.begin():
        s.add(Place(place_id="g1", name="X"))
        await s.flush()
        for minutes, state in ((-1, "proposed"), (10, "proposed"), (-1, "approved")):
            s.add(Booking(user_id=u.id, place_id="g1", party_size=2, local_date=today_ist(), time=time(20),
                          customer_name="A", state=state, expires_at=now_utc() + timedelta(minutes=minutes)))
    assert await worker.expire_proposals() == 1
    async with db.session() as s:
        states = sorted((await s.execute(select(Booking.state))).scalars())
    assert states == ["approved", "expired", "proposed"]
