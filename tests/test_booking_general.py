"""General calls: offered alternatives and the call back, reference codes, any service, inquiries.

Uses the fakes from test_booking (no message is sent, no call placed).
"""

import json
from datetime import time as dtime
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from app import bookings, db, plan, worker
from app.db import Booking, PlanItem
from app.ist import now_utc, today_ist, tomorrow_ist
from tests import test_booking as tb
from tests.conftest import make_user

f = tb.f  # the shared fakes fixture
REAL_ADD_BOOKED_ITEM = plan.add_booked_item
DAY = tomorrow_ist()


def result(outcome="confirmed", agreed="13:00", **extra):
    body = tb.body(outcome=outcome, agreed=agreed)
    body["final_agent_variables"] |= extra
    return body


async def all_bookings():
    async with db.session() as s:
        return (await s.execute(select(Booking).order_by(Booking.id))).scalars().all()


def agent_config(req):
    return json.loads(req.content)["app_config"]


# --- an offered alternative ----------------------------------------------------------------------


async def offered(f, u, outcome="alternative_offered"):
    b = await tb.calling(u)
    await tb.deliver(b, result(outcome, "", offered_date=DAY.isoformat(), offered_time="21:30", notes="busy"))
    return await tb.get(b.id)


@pytest.mark.parametrize("outcome", ["alternative_offered", "declined"])
async def test_alternative_is_offered_to_the_user(f, outcome):
    u = await make_user()
    b = await offered(f, u, outcome)
    assert (b.state, b.offered_date, b.offered_time) == ("alternative", DAY, dtime(21, 30))
    assert b.expires_at > now_utc() + timedelta(minutes=29)
    _, text, buttons = f.sent[-1]
    assert text.startswith("booking.alternative") and f"offered_date={DAY}" in text
    assert "offered_time=21:30" in text and "time=13:00" in text and "booking.confirmed_note" in text
    assert buttons == [[("booking.call_back", f"of:{b.id}:y"), ("booking.no", f"of:{b.id}:n")]]
    assert not f.prism_calls  # nothing was booked, nothing to check


async def test_yes_calls_back_once(f):
    u = await make_user()
    first = await offered(f, u)
    f.dial = lambda req: tb.httpx.Response(200, json={"attempt_id": "att-2"})
    await bookings.on_offer_tap(u, first.id, True, u.tg_chat_id, 77)
    await bookings.on_offer_tap(u, first.id, True, u.tg_chat_id, 77)  # double tap
    (req,) = tb.dials(f)
    old, cb = await all_bookings()
    assert (old.state, old.state_reason) == ("cancelled", "called_back")
    assert (cb.kind, cb.callback_of_id, cb.state, cb.approved_via, cb.approval_msg_id) == (
        "book", first.id, "calling", "button", 77
    )
    assert (cb.local_date, cb.time, cb.party_size, cb.fallback_time) == (DAY, dtime(21, 30), 2, None)
    cfg = agent_config(req)
    av = cfg["agent_variables"]
    assert set(av) == tb.bookings_vars and av["call_purpose"] == "book"
    spoken_day = f"{DAY:%A} {DAY.day} {DAY:%B}"
    assert av["callback_context"] == (
        f"Earlier you offered 9:30 PM on {spoken_day}, and the customer would like that slot."
    )
    assert cfg["app_overrides"]["initial_bot_message"] == (
        "Hello, I'm an AI assistant calling back on behalf of Asha about a table for 2 people. "
        f"You'd offered 9:30 PM on {spoken_day}, and the customer would like that. Could you book it?"
    )
    assert f.edits[0][1:3] == (77, "booking.calling place=Toit")

    # The call back's result goes through the normal rules, Prism included.
    f.prism = tb.prism_says(0.97, "t_2130", 0.95)
    await tb.deliver(cb, result(agreed="21:30") | {"attempt_id": "att-2"})
    cb = await tb.get(cb.id)
    assert cb.state == "confirmed" and cb.callback_of_id == first.id
    assert f.booked_items == [(cb.id, dtime(21, 30))]


async def test_no_drops_the_offer(f):
    u = await make_user()
    b = await offered(f, u)
    await bookings.on_offer_tap(u, b.id, False, u.tg_chat_id, 77)
    assert (await tb.get(b.id)).state == "declined" and len(await all_bookings()) == 1
    assert f.edits[-1][1:3] == (77, "approval.cancelled") and not tb.dials(f)


async def test_expired_offer_is_refused(f):
    u = await make_user()
    b = await offered(f, u)
    async with db.session() as s, s.begin():
        await s.execute(update(Booking).values(expires_at=now_utc() - timedelta(minutes=1)))
    await bookings.on_offer_tap(u, b.id, True, u.tg_chat_id, 77)
    assert f.edits[-1][2] == "approval.expired" and not tb.dials(f) and len(await all_bookings()) == 1
    assert await worker.expire_proposals() == 1
    assert (await tb.get(b.id)).state == "expired"


async def test_another_users_offer_tap(f):
    owner, other = await make_user(1), await make_user(2)
    b = await offered(f, owner)
    await bookings.on_offer_tap(other, b.id, True, other.tg_chat_id, 77)
    await bookings.on_offer_tap(other, b.id, False, other.tg_chat_id, 77)
    assert not tb.dials(f) and not f.edits and (await tb.get(b.id)).state == "alternative"


async def test_a_change_gets_no_offer(f):
    u = await make_user()
    b = await tb.calling(u, kind="cancel")
    await tb.deliver(b, result("alternative_offered", "", offered_time="21:30"))
    assert (await tb.get(b.id)).state == "declined"
    assert f.sent[-1][1].startswith("change.declined")


# --- reference codes -----------------------------------------------------------------------------


async def test_reference_code_is_saved_and_shown(f):
    u = await make_user()
    b = await tb.calling(u)
    f.prism = tb.prism_says(0.97, "t_1300", 0.95)
    await tb.deliver(b, result(reference_code=" A47 "))
    assert (await tb.get(b.id)).reference == "A47"
    assert f.sent[-1][1].startswith("booking.confirmed ") and "booking.reference ref=A47" in f.sent[-1][1]


# --- any service ---------------------------------------------------------------------------------


async def test_haircut_booking_wording_and_plan_item(f, monkeypatch):
    monkeypatch.setattr(plan, "add_booked_item", REAL_ADD_BOOKED_ITEM)
    u = await make_user()
    await tb.add_place()
    out = await bookings.propose(u, place_id="p1", day=DAY, at=dtime(11, 0), service="a haircut")
    _, text, buttons = f.sent[0]
    assert text.startswith("approval.ask_any") and "service=a haircut" in text and "table" not in text
    assert [label for label, _ in buttons[0]] == ["approval.book", "approval.dont"]

    await bookings.on_booking_tap(u, out["booking_id"], True, u.tg_chat_id, 501)
    cfg = agent_config(tb.dials(f)[0])
    assert (cfg["agent_variables"]["service"], cfg["agent_variables"]["party_size"]) == ("a haircut", "")
    assert cfg["app_overrides"]["initial_bot_message"] == (
        "Hello, I'm an AI assistant calling on behalf of a customer, Asha. I'd like to book a haircut for "
        f"{DAY:%A} {DAY.day} {DAY:%B} at 11 AM. Is that possible?"
    )

    f.prism = tb.prism_says(0.97, "t_1100", 0.95)
    await tb.deliver(await tb.get(out["booking_id"]), result(agreed="11:00", reference_code="T12"))
    b = await tb.get(out["booking_id"])
    assert b.state == "confirmed"
    assert f.sent[-1][1].startswith("booking.confirmed_any") and "service=a haircut" in f.sent[-1][1]
    async with db.session() as s:
        item = await s.get(PlanItem, b.plan_item_id)
    assert (item.title, item.kind, item.status) == ("Haircut at Toit", "haircut", "booked")
    (listed,) = await plan.get_items(u, DAY, DAY)
    assert listed["reference"] == "T12"


async def test_failed_service_booking_wording(f):
    u = await make_user()
    b = await tb.calling(u, service="a car service slot")
    await tb.deliver(b, result("declined", ""))
    assert f.sent[-1][1].startswith("booking.declined_any")


async def test_table_needs_a_party_size(f):
    u = await make_user()
    await tb.add_place()
    out = await bookings.propose(u, place_id="p1", day=DAY, at=dtime(20, 0), service="a table by the window")
    assert "party_size" in out["error"] and not f.sent
    await bookings.propose(u, place_id="p1", day=DAY, at=dtime(20, 0), party_size=4, service="a table")
    assert f.sent[0][1].startswith("approval.ask ")  # the table wording, byte for byte as before


# --- inquiries -----------------------------------------------------------------------------------


async def ask(f, u):
    await tb.add_place()
    out = await bookings.propose_inquiry(u, place_id="p1", question="Do you have the iPhone 16 in stock?")
    assert out["status"] == "waiting_for_user_approval"
    return out["booking_id"]


async def test_inquiry_card_dial_and_answer(f):
    u = await make_user()
    bid = await ask(f, u)
    _, text, buttons = f.sent[0]
    assert text == "approval.inquire_ask place=Toit question=Do you have the iPhone 16 in stock"
    assert buttons == [[("approval.call_yes", f"bk:{bid}:y"), ("approval.call_no", f"bk:{bid}:n")]]

    await bookings.on_booking_tap(u, bid, True, u.tg_chat_id, 501)  # no 30-minute lead for a question
    (req,) = tb.dials(f)
    cfg = agent_config(req)
    av, greeting = cfg["agent_variables"], cfg["app_overrides"]["initial_bot_message"]
    assert set(av) == tb.bookings_vars and all(isinstance(v, str) for v in av.values())
    assert (av["call_purpose"], av["question"], av["booking_date_iso"]) == (
        "inquire", "Do you have the iPhone 16 in stock?", today_ist().isoformat()
    )
    assert (av["service"], av["party_size"], av["booking_time"], av["booking_date"]) == ("", "", "", "")
    assert greeting == (
        "Hello, I'm an AI assistant calling on behalf of a customer, Asha. "
        "I have a quick question: Do you have the iPhone 16 in stock?"
    )

    b = await tb.get(bid)
    answer = result("answered", "", answer="Yes, two in black.", reference_code="H9", notes="till 9")
    await tb.deliver(b, answer)
    b = await tb.get(bid)
    assert (b.state, b.answer, b.reference) == ("answered", "Yes, two in black.", "H9")
    assert f.sent[-1] == (
        u.tg_chat_id,
        "inquiry.answered answer=Yes, two in black. place=Toit\nbooking.confirmed_note note=till 9"
        "\nbooking.reference ref=H9",
        None,
    )
    assert not f.prism_calls and not f.booked_items


@pytest.mark.parametrize(
    "body, state, key",
    [
        (tb.body(status="no_answer"), "not_reached", "booking.not_reached"),
        (result("unclear", ""), "unclear", "inquiry.unclear"),
        (result("answered", ""), "unclear", "inquiry.unclear"),  # "answered" without an answer
    ],
)
async def test_inquiry_without_an_answer(f, body, state, key):
    u = await make_user()
    b = await tb.calling(u, kind="inquire", question="Open on Sunday?", party_size=None, fallback_time=None)
    await tb.deliver(b, body)
    assert (await tb.get(b.id)).state == state
    text, buttons = f.sent[-1][1:]
    assert text.startswith(key) and f"phone={tb.PHONE}" in text and buttons is None
