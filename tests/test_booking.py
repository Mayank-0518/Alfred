"""Booking: approval, the gate, the one call and its result (docs/design.md §6.4–6.9, §14).

Every outside service is faked: Telegram, i18n, Prism, places, plan, the planner, and the Voice Agents
HTTP API (through httpx.MockTransport). No test sends a message or places a call.
"""

import asyncio
import json
from datetime import datetime, timedelta
from datetime import time as dtime

import httpx
import pytest
from sqlalchemy import select, update

from app import agent, bookings, db, i18n, places, plan, sarvam, telegram
from app.config import get_settings
from app.db import Booking, Event, Place, UsageDaily
from app.ist import IST, now_utc, today_ist, tomorrow_ist
from tests.conftest import make_user

PHONE = "+918012345678"
TEST_PHONE = "+919900000000"


class Fakes:
    def __init__(self):
        self.sent: list[tuple[int, str, object]] = []
        self.edits: list[tuple[int, int, str, object]] = []
        self.requests: list[httpx.Request] = []
        self.dial = lambda req: httpx.Response(200, json={"attempt_id": "att-1"})
        self.analytics = lambda req: httpx.Response(200, json={"items": []})
        self.prism: dict | Exception = {}
        self.prism_calls: list = []
        self.open: bool | None = True
        self.planner: list[str] = []
        self.booked_items: list = []

    def texts(self):
        return [t for _, t, _ in self.sent]


@pytest.fixture
def f(monkeypatch):
    fk = Fakes()

    async def t(key, lang, script, **v):
        return key + "".join(f" {k}={val}" for k, val in sorted(v.items()))

    async def send_message(chat_id, text, buttons=None):
        fk.sent.append((chat_id, text, buttons))
        return 500 + len(fk.sent)

    async def edit_message(chat_id, message_id, text, buttons=None):
        fk.edits.append((chat_id, message_id, text, buttons))

    async def decide(state, questions):
        fk.prism_calls.append((state, questions))
        if isinstance(fk.prism, Exception):
            raise fk.prism
        return fk.prism

    async def refresh(place_id):
        async with db.session() as s, s.begin():
            await s.execute(update(Place).where(Place.place_id == place_id).values(fetched_at=now_utc()))
            return await s.get(Place, place_id)

    async def add_booked_item(booking, agreed):
        fk.booked_items.append((booking.id, agreed))
        return None

    async def handle_user_text(user, text, event_id):
        fk.planner.append(text)

    def handler(req: httpx.Request):
        fk.requests.append(req)
        return fk.dial(req) if req.method == "POST" else fk.analytics(req)

    monkeypatch.setattr(i18n, "t", t)
    monkeypatch.setattr(i18n, "fmt_date", lambda d, lang: d.isoformat())
    monkeypatch.setattr(i18n, "fmt_time", lambda x, lang: x.strftime("%H:%M"))
    monkeypatch.setattr(telegram, "send_message", send_message)
    monkeypatch.setattr(telegram, "edit_message", edit_message)
    monkeypatch.setattr(sarvam, "decide", decide)
    monkeypatch.setattr(places, "refresh", refresh)
    monkeypatch.setattr(places, "is_open_at", lambda place, when: fk.open)
    monkeypatch.setattr(plan, "add_booked_item", add_booked_item)
    monkeypatch.setattr(agent, "handle_user_text", handle_user_text)
    monkeypatch.setattr(
        bookings, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    # Noon IST, inside calling hours, whatever the real clock says.
    monkeypatch.setattr(bookings, "now_ist", lambda: datetime.combine(today_ist(), dtime(12, 0), IST))
    s = get_settings()
    for k, v in {
        "calls_enabled": True,
        "call_user_allowlist": "*",
        "app_env": "dev",
        "call_test_number": TEST_PHONE,
        "sarvam_voice_api_key": "vkey",
        "sarvam_call_app_id": "caller",
        "sarvam_call_app_version": 1,
        "public_url": "https://bot.example",
    }.items():
        monkeypatch.setattr(s, k, v)
    return fk


async def add_place(phone=PHONE, fetched_at=None, place_id="p1"):
    async with db.session() as s, s.begin():
        s.add(Place(place_id=place_id, name="Toit", phone_e164=phone, fetched_at=fetched_at or now_utc()))


async def add_booking(user, state="proposed", **kw) -> Booking:
    values = dict(
        user_id=user.id,
        place_id="p1",
        party_size=2,
        local_date=tomorrow_ist(),
        time=dtime(13, 0),
        fallback_time=dtime(13, 30),
        customer_name="Asha",
        state=state,
        expires_at=now_utc() + timedelta(minutes=30),
        approval_msg_id=42,
    )
    if state != "proposed":
        values["approved_at"] = now_utc()
    values.update(kw)
    async with db.session() as s, s.begin():
        b = Booking(**values)
        s.add(b)
        await s.flush()
    return b


async def get(booking_id) -> Booking:
    async with db.session() as s:
        return await s.get(Booking, booking_id)


bookings_vars = {
    "call_purpose", "place_name", "service", "party_size", "booking_date", "booking_date_iso", "booking_time",
    "fallback_time", "customer_first_name", "note", "original_date", "original_time", "original_reference",
    "question", "callback_context",
}


def dials(fk):
    return [r for r in fk.requests if r.method == "POST"]


# --- propose -------------------------------------------------------------------------------------


async def test_propose_sends_card_and_supersedes(f):
    u = await make_user()
    await add_place()
    old = await add_booking(u)
    out = await bookings.propose(
        u, place_id="p1", day=tomorrow_ist(), at=dtime(19, 0), party_size=2, fallback=dtime(19, 30)
    )
    assert out["status"] == "waiting_for_user_approval"
    b = await get(out["booking_id"])
    assert (b.state, b.customer_name, b.approval_msg_id) == ("proposed", "Asha", 501)
    assert (await get(old.id)).state_reason == "superseded"
    assert f.edits[0][1:3] == (42, "approval.replaced")
    chat, text, buttons = f.sent[0]
    assert "approval.ask" in text and "approval.fallback" in text
    assert [cb for _, cb in buttons[0]] == [f"bk:{b.id}:y", f"bk:{b.id}:n"]


@pytest.mark.parametrize(
    "kw, open_, phone",
    [
        ({"day": "today", "at": dtime(0, 0)}, True, PHONE),  # in the past
        ({}, False, PHONE),
        ({}, True, None),
        ({"fallback": dtime(21, 0)}, True, PHONE),
        ({"party_size": 25}, True, PHONE),
    ],
)
async def test_propose_refuses(f, monkeypatch, kw, open_, phone):
    monkeypatch.setattr(get_settings(), "app_env", "prod")  # the phone rules apply only in prod
    u = await make_user()
    await add_place(phone=phone)
    f.open = open_
    args = {"place_id": "p1", "day": tomorrow_ist(), "at": dtime(19, 0), "party_size": 2} | kw
    if args["day"] == "today":
        args["day"] = today_ist()
    out = await bookings.propose(u, **args)
    assert "error" in out and not f.sent


# --- approval and the gate -----------------------------------------------------------------------


async def test_dev_books_a_place_without_a_phone_on_the_test_number(f):
    """OpenStreetMap rarely lists phones; outside prod the call rings CALL_TEST_NUMBER anyway."""
    u = await make_user()
    await add_place(phone=None)
    out = await bookings.propose(u, place_id="p1", day=tomorrow_ist(), at=dtime(19, 0), party_size=2)
    assert out["status"] == "waiting_for_user_approval"
    await bookings.on_booking_tap(u, out["booking_id"], True, u.tg_chat_id, 42)
    (req,) = dials(f)
    assert json.loads(req.content)["user_config"]["user_phone_number"] == TEST_PHONE


async def test_tap_yes_dials_once(f):
    u = await make_user()
    await add_place()
    b = await add_booking(u)
    await bookings.on_booking_tap(u, b.id, True, u.tg_chat_id, 42)
    b = await get(b.id)
    assert (b.state, b.attempt_id, b.dialled_number, b.approved_via) == (
        "calling",
        "att-1",
        TEST_PHONE,
        "button",
    )
    (req,) = dials(f)
    assert req.headers["X-API-Key"] == "vkey"
    body = json.loads(req.content)
    assert body["user_config"]["user_phone_number"] == TEST_PHONE  # never the real number outside prod
    av = body["app_config"]["agent_variables"]
    assert (av["booking_time"], av["fallback_time"], av["party_size"]) == ("1 PM", "1:30 PM", "2")
    assert set(av) == bookings_vars and all(isinstance(v, str) for v in av.values())  # always all of them
    assert (av["call_purpose"], av["service"], av["original_date"], av["question"]) == (
        "book", "a table for 2 people", "", ""
    )
    assert body["app_config"]["app_overrides"]["initial_bot_message"] == (
        "Hello, I'm an AI assistant calling on behalf of a customer, Asha. I'd like to book a table for 2 "
        f"people for {av['booking_date']} at 1 PM. Is that possible?"
    )
    assert body["webhook_config"]["url"] == f"https://bot.example/calls/{b.call_token}"
    assert f.edits[0][2].startswith("booking.calling")
    async with db.session() as s:
        check = (await s.execute(select(Event).where(Event.kind == "call_check"))).scalar_one()
        used = (await s.execute(select(UsageDaily.count).where(UsageDaily.kind == "call"))).scalar_one()
    assert check.source_id == f"callcheck:{b.id}:0" and check.run_after > now_utc() + timedelta(minutes=9)
    assert used == 1


async def test_prod_dials_the_place_number(f, monkeypatch):
    monkeypatch.setattr(get_settings(), "app_env", "prod")
    u = await make_user()
    await add_place()
    b = await add_booking(u)
    await bookings.on_booking_tap(u, b.id, True, u.tg_chat_id, 42)
    assert json.loads(dials(f)[0].content)["user_config"]["user_phone_number"] == PHONE


async def test_no_approval_no_call(f):
    u = await make_user()
    await add_place()
    b = await add_booking(u)  # still proposed
    await bookings.place_call(u, b)
    assert not dials(f) and (await get(b.id)).state == "proposed"


async def test_expired_tap(f):
    u = await make_user()
    await add_place()
    b = await add_booking(u, expires_at=now_utc() - timedelta(minutes=1))
    await bookings.on_booking_tap(u, b.id, True, u.tg_chat_id, 42)
    assert not dials(f) and f.edits[0][2] == "approval.expired"


async def test_another_users_tap(f):
    owner, other = await make_user(1), await make_user(2)
    await add_place()
    b = await add_booking(owner)
    await bookings.on_booking_tap(other, b.id, True, other.tg_chat_id, 42)
    await bookings.on_booking_tap(other, b.id, False, other.tg_chat_id, 42)
    assert not dials(f) and not f.edits and (await get(b.id)).state == "proposed"


async def test_double_tap(f):
    u = await make_user()
    await add_place()
    b = await add_booking(u)
    await bookings.on_booking_tap(u, b.id, True, u.tg_chat_id, 42)
    await bookings.on_booking_tap(u, b.id, True, u.tg_chat_id, 42)
    assert len(dials(f)) == 1


async def test_two_concurrent_claims(f):
    u = await make_user()
    await add_place()
    b = await add_booking(u, state="approved")
    await asyncio.gather(bookings.place_call(u, b), bookings.place_call(u, b), bookings.place_call(u, b))
    assert len(dials(f)) == 1


async def test_tap_no_cancels(f):
    u = await make_user()
    await add_place()
    b = await add_booking(u)
    await bookings.on_booking_tap(u, b.id, False, u.tg_chat_id, 42)
    b = await get(b.id)
    assert (b.state, b.state_reason) == ("cancelled", "user_declined")
    assert f.edits[0][2] == "approval.cancelled" and not dials(f)


async def busy(u):
    other = await make_user(999)
    for i in range(3):
        await add_booking(other, state="calling", attempt_id=f"x{i}")


async def at_limit(u):
    async with db.session() as s, s.begin():
        await db.bump_usage(s, u.id, today_ist(), "call", 3)


async def test_dev_calls_any_hour_on_the_test_number(f, monkeypatch):
    """Outside prod the call rings our own phone, so a closed place or 22:00 doesn't stop a demo."""
    monkeypatch.setattr(bookings, "now_ist", lambda: datetime.combine(today_ist(), dtime(22, 0), IST))
    f.open = False
    u = await make_user()
    await add_place()
    b = await add_booking(u, state="approved")
    await bookings.place_call(u, await get(b.id))
    (req,) = dials(f)
    assert json.loads(req.content)["user_config"]["user_phone_number"] == TEST_PHONE


@pytest.mark.parametrize(
    "reason, setup",
    [
        ("disabled", lambda f, mp, u: mp.setattr(get_settings(), "calls_enabled", False)),
        ("disabled", lambda f, mp, u: mp.setattr(get_settings(), "call_test_number", "")),
        ("not_allowed", lambda f, mp, u: mp.setattr(get_settings(), "call_user_allowlist", "5,6")),
        ("limit", lambda f, mp, u: (mp.setattr(get_settings(), "limit_calls", 3), at_limit(u))[1]),
        ("busy", lambda f, mp, u: busy(u)),
        ("no_phone", lambda f, mp, u: (mp.setattr(get_settings(), "app_env", "prod"), _set_phone(None))[1]),
        (
            "closed_now",
            lambda f, mp, u: (mp.setattr(get_settings(), "app_env", "prod"), setattr(f, "open", False)),
        ),
        (
            "closed_now",
            lambda f, mp, u: (
                mp.setattr(get_settings(), "app_env", "prod"),
                mp.setattr(bookings, "now_ist", lambda: datetime.combine(today_ist(), dtime(22, 0), IST)),
            ),
        ),
        ("too_late", lambda f, mp, u: _set_booking_time()),
    ],
)
async def test_gate_refusals(f, monkeypatch, reason, setup):
    u = await make_user()
    await add_place()
    b = await add_booking(u, state="approved")
    result = setup(f, monkeypatch, u)
    if asyncio.iscoroutine(result):
        await result
    await bookings.place_call(u, await get(b.id))
    b = await get(b.id)
    assert (b.state, b.state_reason) == ("not_called", reason)
    assert not dials(f)
    text, buttons = f.edits[-1][2], f.edits[-1][3]
    assert text.startswith("booking.not_called") and f"reason=booking.reason.{reason}" in text
    assert buttons == [[("booking.try_another", f"alt:{b.id}")]]


async def _set_phone(phone):
    async with db.session() as s, s.begin():
        await s.execute(update(Place).values(phone_e164=phone))


async def _set_booking_time():
    async with db.session() as s, s.begin():
        soon = (now_utc() + timedelta(minutes=10)).astimezone(IST)
        await s.execute(
            update(Booking).values(local_date=soon.date(), time=soon.time().replace(microsecond=0))
        )


async def test_no_per_user_cap_by_default(f):
    assert get_settings().limit_calls == 0
    u = await make_user()
    await add_place()
    b = await add_booking(u, state="approved")
    async with db.session() as s, s.begin():
        await db.bump_usage(s, u.id, today_ist(), "call", 50)
    await bookings.place_call(u, b)
    assert (await get(b.id)).state == "calling" and len(dials(f)) == 1


async def test_stale_place_is_refreshed(f):
    u = await make_user()
    await add_place(fetched_at=now_utc() - timedelta(hours=2))
    b = await add_booking(u, state="approved")
    await bookings.place_call(u, b)
    async with db.session() as s:
        assert (await s.get(Place, "p1")).fetched_at > now_utc() - timedelta(minutes=1)
    assert len(dials(f)) == 1


@pytest.mark.parametrize(
    "response, reason",
    [
        (lambda req: httpx.Response(500), "dial_unknown"),
        (lambda req: httpx.Response(409), "dial_rejected"),
        (lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("slow")), "dial_unknown"),
    ],
)
async def test_dial_failure_is_unclear_and_never_retried(f, response, reason):
    u = await make_user()
    await add_place()
    b = await add_booking(u, state="approved")
    f.dial = response
    await bookings.place_call(u, b)
    b = await get(b.id)
    assert (b.state, b.state_reason) == ("unclear", reason)
    assert len(dials(f)) == 1
    assert f.edits[-1][2].startswith("booking.unclear") and f"phone={PHONE}" in f.edits[-1][2]
    await bookings.place_call(u, b)  # a retried event can't dial again
    assert len(dials(f)) == 1


async def test_restart_between_claim_and_dial(f):
    u = await make_user()
    await add_place()
    stuck = await add_booking(u, state="calling", call_started_at=now_utc() - timedelta(minutes=3))
    fresh = await add_booking(u, state="calling", call_started_at=now_utc() - timedelta(seconds=30))
    await bookings.sweep_stuck_calls()
    s1, s2 = await get(stuck.id), await get(fresh.id)
    assert (s1.state, s1.state_reason) == ("unclear", "dial_unknown")
    assert s2.state == "calling"
    assert len(f.sent) == 1 and f.sent[0][1].startswith("booking.unclear")
    assert not dials(f)


# --- typed approval ------------------------------------------------------------------------------


async def test_typed_yes_approves_and_calls(f):
    u = await make_user()
    await add_place()
    b = await add_booking(u)
    f.prism = {"approve": {"noul": 0.95}, "changes": {"noul": 0.05}}
    assert await bookings.try_typed_approval(u, "haan kar do") is True
    b = await get(b.id)
    assert (b.state, b.approved_via, b.approval_p) == ("calling", "text", pytest.approx(0.95))
    assert f.prism_calls[0][0]["user_reply"] == "haan kar do"
    assert len(dials(f)) == 1


async def test_typed_unsure_yes_asks_for_tap(f):
    u = await make_user()
    await add_place()
    b = await add_booking(u)
    f.prism = {"approve": {"noul": 0.85}, "changes": {"noul": 0.1}}
    assert await bookings.try_typed_approval(u, "haan") is True  # handled: no planner turn on top
    assert f.sent[0][1] == "approval.tap_please" and f.sent[0][2][0][0][1] == f"bk:{b.id}:y"
    assert (await get(b.id)).state == "proposed" and not dials(f)


async def test_typed_change_goes_to_planner(f):
    u = await make_user()
    await add_place()
    b = await add_booking(u)
    f.prism = {"approve": {"noul": 0.6}, "changes": {"noul": 0.9}}
    assert await bookings.try_typed_approval(u, "haan but 6 baje") is False
    assert not f.sent and (await get(b.id)).state == "proposed"


async def test_typed_prism_down_asks_for_tap(f):
    u = await make_user()
    await add_place()
    await add_booking(u)
    f.prism = RuntimeError("down")
    assert await bookings.try_typed_approval(u, "yes") is False
    assert f.sent[0][1] == "approval.tap_please" and not dials(f)


async def test_typed_without_proposal(f):
    u = await make_user()
    assert await bookings.try_typed_approval(u, "yes") is False
    assert not f.prism_calls


# --- call results --------------------------------------------------------------------------------


async def calling(u, **kw):
    await add_place()
    return await add_booking(
        u,
        state="calling",
        attempt_id="att-1",
        call_token="tok",
        call_started_at=now_utc() - timedelta(minutes=2),
        **kw,
    )


def body(status="connected", outcome="confirmed", agreed="13:00", notes=""):
    connected = status == "connected"
    return {
        "attempt_id": "att-1",
        "status": status,
        "duration": 40.0 if connected else None,
        "interaction_id": "20261227/abc" if connected else None,
        "failure_reason": None
        if connected
        else "exotel: Phone number +918012345678 is registered under NDNC",
        "final_agent_variables": {"booking_outcome": outcome, "agreed_time": agreed, "notes": notes}
        if connected
        else None,
        "interaction_transcript": [
            {"role": "agent", "en_text": "Table for 2 at 1 PM?"},
            {"role": "user", "en_text": "Yes, done."},
        ]
        if connected
        else None,
    }


def prism_says(confirmed, time_key, time_p):
    return {
        "outcome": {"probabilities": {"confirmed": confirmed, "declined": 0, "unclear": 1 - confirmed}},
        "agreed_time": {"probabilities": {time_key: time_p}},
    }


async def deliver(b, payload_body):
    await bookings.handle_call_result(
        Event(
            id=1,
            user_id=b.user_id,
            source_id="call:att-1",
            kind="call_result",
            payload={"booking_id": b.id, "body": payload_body},
        )
    )


async def test_confirmed(f):
    u = await make_user()
    b = await calling(u)
    f.prism = prism_says(0.97, "t_1300", 0.95)
    await deliver(b, body(notes="held for 15 minutes"))
    b = await get(b.id)
    assert (b.state, b.agent_outcome, b.agent_time, b.call_status) == (
        "confirmed",
        "confirmed",
        "13:00",
        "connected",
    )
    assert b.prism_confirmed_p == pytest.approx(0.97)
    assert f.booked_items == [(b.id, dtime(13, 0))]
    assert f.sent[0][1].startswith("booking.confirmed") and "booking.confirmed_note" in f.sent[0][1]
    assert f.sent[0][2] is None  # no "try another" on success


async def test_confirmed_at_fallback(f):
    u = await make_user()
    b = await calling(u)
    f.prism = prism_says(0.95, "t_1330", 0.92)
    await deliver(b, body(agreed="13:30"))
    assert (await get(b.id)).state == "confirmed"
    assert f.booked_items == [(b.id, dtime(13, 30))]
    assert "time=13:30" in f.sent[0][1]


async def test_unapproved_time_is_unclear(f):
    u = await make_user()
    b = await calling(u)
    await deliver(b, body(agreed="15:00"))
    assert (await get(b.id)).state == "unclear" and not f.prism_calls and not f.booked_items
    assert f.sent[0][1].startswith("booking.unclear") and f.sent[0][2] == [
        [("booking.try_another", f"alt:{b.id}")]
    ]


@pytest.mark.parametrize(
    "prism", [prism_says(0.7, "t_1300", 0.95), prism_says(0.95, "t_1300", 0.6), RuntimeError("prism down")]
)
async def test_prism_disagrees_is_unclear(f, prism):
    u = await make_user()
    b = await calling(u)
    f.prism = prism
    await deliver(b, body())
    assert (await get(b.id)).state == "unclear" and not f.booked_items


@pytest.mark.parametrize(
    "outcome, state, key",
    [
        ("declined", "declined", "booking.declined"),
        ("call_back_later", "unclear", "booking.unclear"),
        ("unclear", "unclear", "booking.unclear"),
    ],
)
async def test_agent_outcomes(f, outcome, state, key):
    u = await make_user()
    b = await calling(u)
    await deliver(b, body(outcome=outcome, agreed=""))
    assert (await get(b.id)).state == state
    assert f.sent[0][1].startswith(key)


@pytest.mark.parametrize("status", ["no_answer", "busy", "failed"])
async def test_not_reached(f, status, caplog):
    u = await make_user()
    b = await calling(u)
    await deliver(b, body(status=status))
    b = await get(b.id)
    assert (b.state, b.call_status) == ("not_reached", status)
    assert f.sent[0][1].startswith("booking.not_reached") and f"phone={PHONE}" in f.sent[0][1]
    assert PHONE not in caplog.text


async def test_repeat_and_wrong_attempt_are_ignored(f):
    u = await make_user()
    b = await calling(u)
    await deliver(b, {**body(), "attempt_id": "other"})
    assert (await get(b.id)).state == "calling" and not f.sent
    await deliver(b, body(outcome="declined"))
    await deliver(b, body(outcome="declined"))
    assert len(f.sent) == 1


# --- missing webhook: analytics ------------------------------------------------------------------


def check_event(b, n=0):
    return Event(
        id=2,
        user_id=b.user_id,
        source_id=f"callcheck:{b.id}:{n}",
        kind="call_check",
        payload={"booking_id": b.id, "n": n},
    )


async def test_missing_webhook_uses_analytics(f):
    u = await make_user()
    b = await calling(u)
    f.prism = prism_says(0.96, "t_1300", 0.93)

    def analytics(req):
        if req.url.path.endswith("/attempts"):
            assert json.loads(req.url.params["filter_conditions"])[0]["value"] == "att-1"
            assert req.url.params["end_datetime"]
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "attempt_id": "att-1",
                            "connectivity_status": "connected",
                            "duration_in_seconds": 50,
                            "interaction_id": "20261227/abc",
                            "agent_variables": {"booking_outcome": "confirmed", "agreed_time": "13:00"},
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "messages": [{"role": "assistant", "content": "1 PM?"}, {"role": "user", "content": "Yes"}]
            },
        )

    f.analytics = analytics
    await bookings.handle_call_check(check_event(b))
    assert (await get(b.id)).state == "confirmed"
    assert f.prism_calls[0][0]["transcript"][0]["role"] == "agent"
    assert all(r.headers["X-API-Key"] == "vkey" for r in f.requests)


async def test_analytics_not_found_requeues(f):
    u = await make_user()
    b = await calling(u)
    await bookings.handle_call_check(check_event(b))
    async with db.session() as s:
        e = (await s.execute(select(Event).where(Event.kind == "call_check"))).scalar_one()
    assert e.source_id == f"callcheck:{b.id}:1" and e.payload["n"] == 1
    assert e.run_after > now_utc() + timedelta(minutes=4)
    assert (await get(b.id)).state == "calling" and not f.sent


async def test_analytics_gives_up_after_30_minutes(f):
    u = await make_user()
    await add_place()
    b = await add_booking(
        u, state="calling", attempt_id="att-1", call_started_at=now_utc() - timedelta(minutes=31)
    )
    f.analytics = lambda req: httpx.Response(503)
    await bookings.handle_call_check(check_event(b, 5))
    b = await get(b.id)
    assert (b.state, b.state_reason) == ("unclear", "no_result")
    assert f.sent[0][1].startswith("booking.unclear")


async def test_check_after_result_does_nothing(f):
    u = await make_user()
    b = await calling(u)
    await deliver(b, body(outcome="declined"))
    await bookings.handle_call_check(check_event(b))
    assert not f.requests and len(f.sent) == 1


# --- try another place ---------------------------------------------------------------------------


async def test_alternative_tap(f):
    u = await make_user()
    await add_place()
    bad = await add_booking(u, state="declined")
    good = await add_booking(u, state="confirmed")
    other = await make_user(2)
    await bookings.on_alternative_tap(u, good.id, 1)
    await bookings.on_alternative_tap(other, bad.id, 1)
    assert not f.planner
    await bookings.on_alternative_tap(u, bad.id, 1)
    assert f.planner == [
        "The booking at Toit didn't work (they had no table). Suggest the next place from the same search."
    ]


def test_spoken_and_parsed_times():
    assert [bookings._spoken(dtime(h, m)) for h, m in [(17, 0), (17, 30), (12, 0), (0, 15)]] == [
        "5 PM",
        "5:30 PM",
        "12 PM",
        "12:15 AM",
    ]
    assert bookings._parse_time("17:30") == dtime(17, 30)
    assert bookings._parse_time("5:30 PM") == dtime(17, 30)
    assert bookings._parse_time("") is None and bookings._parse_time("soon") is None
