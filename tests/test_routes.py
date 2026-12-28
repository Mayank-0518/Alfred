from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select

from app import db
from app.db import Booking, Event, Place, User
from app.ist import now_utc, today_ist
from app.main import app
from tests.conftest import make_user

SECRET = {"X-Telegram-Bot-Api-Secret-Token": "test-secret"}


@pytest.fixture
async def client():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


def text_update(update_id, user_id=42, chat_type="private", text="hi"):
    return {"update_id": update_id, "message": {
        "message_id": 1, "from": {"id": user_id, "is_bot": False, "first_name": "Ravi"},
        "chat": {"id": user_id, "type": chat_type}, "text": text}}


async def count(model):
    async with db.session() as s:
        return (await s.execute(select(func.count()).select_from(model))).scalar_one()


async def test_healthz(client):
    assert (await client.get("/healthz")).json() == {"ok": True}


async def test_telegram_rejects_wrong_secret(client):
    r = await client.post("/telegram", json=text_update(1), headers={"X-Telegram-Bot-Api-Secret-Token": "x"})
    assert r.status_code == 401
    assert await count(Event) == 0


async def test_telegram_saves_user_and_event_once(client):
    for _ in range(2):  # Telegram resends an update it thinks failed
        assert (await client.post("/telegram", json=text_update(7), headers=SECRET)).status_code == 200
    async with db.session() as s:
        user = (await s.execute(select(User))).scalar_one()
        event = (await s.execute(select(Event))).scalar_one()
    assert (user.tg_user_id, user.first_name) == (42, "Ravi")
    assert (event.source_id, event.kind, event.user_id) == ("tg:7", "tg_update", user.id)


async def test_telegram_ignores_groups(client):
    r = await client.post("/telegram", json=text_update(8, chat_type="group"), headers=SECRET)
    assert r.status_code == 200
    assert await count(Event) == 0 and await count(User) == 0


async def make_calling_booking(attempt_id="att-1", state="calling"):
    u = await make_user()
    async with db.session() as s, s.begin():
        s.add(Place(place_id="g1", name="Mainland China"))
        await s.flush()
        b = Booking(user_id=u.id, place_id="g1", party_size=2, local_date=today_ist(),
                    time=(now_utc() + timedelta(hours=3)).time(), customer_name="Asha",
                    expires_at=now_utc() + timedelta(minutes=30), state=state,
                    call_token="tok-secret", attempt_id=attempt_id)
        s.add(b)
    return b


async def test_call_result_unknown_token(client):
    assert (await client.post("/calls/nope", json={"attempt_id": "x"})).status_code == 404


async def test_call_result_wrong_attempt(client):
    await make_calling_booking()
    assert (await client.post("/calls/tok-secret", json={"attempt_id": "other"})).status_code == 400
    assert await count(Event) == 0


async def test_call_result_queued_once(client):
    b = await make_calling_booking()
    body = {"attempt_id": "att-1", "status": "connected"}
    for _ in range(2):
        assert (await client.post("/calls/tok-secret", json=body)).status_code == 200
    async with db.session() as s:
        event = (await s.execute(select(Event))).scalar_one()
    assert event.kind == "call_result"
    assert event.payload == {"booking_id": b.id, "body": body}


async def test_call_result_after_handled_is_ignored(client):
    await make_calling_booking(state="confirmed")
    assert (await client.post("/calls/tok-secret", json={"attempt_id": "att-1"})).status_code == 200
    assert await count(Event) == 0


async def test_landing_page_links_to_the_bot(client):
    r = await client.get("/")
    assert r.status_code == 200 and "https://t.me/alfredmk_bot" in r.text
