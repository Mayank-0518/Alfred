"""The glue between packages, with every other package faked."""

import pytest
from sqlalchemy import select

from app import agent, bookings, db, handlers, i18n, sarvam, telegram
from app.db import Booking, Event, Place, User
from app.ist import now_utc, today_ist
from tests.conftest import make_user


@pytest.fixture
def fakes(monkeypatch):
    calls = []

    def rec(name, result=None):
        async def f(*args, **kw):
            calls.append((name, args, kw))
            return result
        return f

    monkeypatch.setattr(i18n, "t", lambda key, lang, script, **v: _t(key))
    monkeypatch.setattr(telegram, "send_message", rec("send_message", 1))
    monkeypatch.setattr(telegram, "answer_callback", rec("answer_callback"))
    monkeypatch.setattr(sarvam, "identify_language", rec("lid", ("hi-IN", "Latn")))
    monkeypatch.setattr(bookings, "try_typed_approval", rec("typed_approval", False))
    monkeypatch.setattr(bookings, "on_booking_tap", rec("booking_tap"))
    monkeypatch.setattr(agent, "handle_user_text", rec("planner"))
    monkeypatch.setattr(agent, "delete_remote_session", rec("delete_session"))
    return calls


async def _t(key):
    return key


def names(calls):
    return [c[0] for c in calls]


def event_for(user, update, eid=1):
    return Event(id=eid, user_id=user.id, source_id=f"tg:{eid}", kind="tg_update", payload=update)


def msg(text):
    return {"message": {"text": text, "date": 1_700_000_000}}


async def test_text_goes_to_planner_and_sets_language(fakes):
    u = await make_user()
    await handlers.handle_tg_update(event_for(u, msg("kal 5 baje Chinese khana hai")))
    assert names(fakes) == ["lid", "typed_approval", "planner"]
    async with db.session() as s:
        assert (await s.get(User, u.id)).lang == "hi-IN"


async def test_typed_approval_stops_the_planner(fakes, monkeypatch):
    async def approved(user, text, sent_before=None):
        return True
    monkeypatch.setattr(bookings, "try_typed_approval", approved)
    u = await make_user()
    await handlers.handle_tg_update(event_for(u, msg("ok")))
    assert "planner" not in names(fakes)


async def test_message_limit(fakes, monkeypatch):
    monkeypatch.setattr(handlers.get_settings(), "limit_messages", 1)
    u = await make_user()
    await handlers.handle_tg_update(event_for(u, msg("one"), 1))
    await handlers.handle_tg_update(event_for(u, msg("two"), 2))
    assert names(fakes) == ["typed_approval", "planner", "send_message"]
    assert fakes[-1][1][1] == "limit.messages"


async def test_booking_tap_is_routed_with_ints(fakes):
    u = await make_user()
    cq = {"callback_query": {"id": "c1", "data": "bk:17:y", "message": {"message_id": 9, "chat": {"id": 5}}}}
    await handlers.handle_tg_update(event_for(u, cq))
    assert fakes[0][0] == "answer_callback"
    assert fakes[1][0] == "booking_tap" and fakes[1][1][1:] == (17, True, 5, 9)


async def test_garbage_callback_does_not_crash(fakes):
    u = await make_user()
    for data in ("bk:abc:y", "zz", "", "cq:1"):
        await handlers.handle_tg_update(event_for(u, {"callback_query": {"id": "c", "data": data}}))
    assert "booking_tap" not in names(fakes)


async def test_forget_waits_for_a_call_in_progress(fakes):
    u = await make_user()
    async with db.session() as s, s.begin():
        s.add(Place(place_id="g1", name="X"))
        await s.flush()
        s.add(Booking(user_id=u.id, place_id="g1", party_size=2, local_date=today_ist(),
                      time=now_utc().time(), customer_name="A", state="calling", expires_at=now_utc()))
    await handlers.forget(u)
    assert fakes[-1][1][1] == "forget.busy"
    async with db.session() as s:
        assert await s.get(User, u.id) is not None


async def test_forget_deletes_everything(fakes):
    u = await make_user()
    async with db.session() as s, s.begin():
        s.add(db.PlannerSession(user_id=u.id, local_date=today_ist(), sarvam_session_id="conv_1"))
    await handlers.forget(u)
    assert ("delete_session", ("conv_1",), {}) in fakes
    async with db.session() as s:
        assert (await s.execute(select(User))).first() is None
        assert (await s.execute(select(db.PlannerSession))).first() is None
