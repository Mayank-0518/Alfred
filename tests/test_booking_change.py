"""Calls to cancel or move a confirmed booking: propose, approve, one dial, result (docs/design.md §6.4–6.9).

Uses the fakes from test_booking (no message is sent, no call placed); plan items are real.
"""

import json
from datetime import time as dtime
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import bookings, db, plan, tools
from app.db import Booking, PlanItem
from app.ist import IST, now_utc, tomorrow_ist
from tests import test_booking as tb
from tests.conftest import make_user

f = tb.f  # the shared fakes fixture
REAL_ADD_BOOKED_ITEM = plan.add_booked_item
DAY = tomorrow_ist()
NEW_DAY = DAY + timedelta(days=1)


@pytest.fixture
def fk(f, monkeypatch):
    monkeypatch.setattr(plan, "add_booked_item", REAL_ADD_BOOKED_ITEM)
    return f


async def booked(u, **kw):
    """A booking confirmed at its fallback time (13:30) and its plan item, titled by the planner."""
    await tb.add_place()
    orig = await tb.add_booking(u, state="confirmed", agent_time="13:30", agent_outcome="confirmed", **kw)
    item_id = await REAL_ADD_BOOKED_ITEM(orig, dtime(13, 30))
    async with db.session() as s, s.begin():
        item = await s.get(PlanItem, item_id)
        item.title = "Anniversary dinner"
        (await s.get(Booking, orig.id)).plan_item_id = item_id
    return orig, item_id


async def item(item_id) -> PlanItem:
    async with db.session() as s:
        return await s.get(PlanItem, item_id)


async def approve_and_dial(fk, u, out):
    await bookings.on_booking_tap(u, out["booking_id"], True, u.tg_chat_id, 501)
    (req,) = tb.dials(fk)
    return json.loads(req.content)["app_config"]


async def change_calling(u, kind, **kw):
    orig, item_id = await booked(u)
    change = await tb.add_booking(
        u, state="calling", kind=kind, original_booking_id=orig.id, attempt_id="att-1",
        call_token="tok", call_started_at=now_utc() - timedelta(minutes=2), **kw,
    )
    return orig, item_id, change


# --- propose -------------------------------------------------------------------------------------


async def test_propose_change_refuses(fk):
    u, other = await make_user(), await make_user(2)
    orig, item_id = await booked(u)
    plain = await plan.save_item(u, title="Walk", kind="other", day=DAY, start=dtime(7, 0))

    async def err(user=u, **kw):
        out = await bookings.propose_change(user, **({"item_id": item_id, "action": "move"} | kw))
        return out.get("error")

    assert "not found" in await err(other, action="cancel")
    assert "no confirmed booking" in await err(item_id=plain["item_id"], action="cancel")
    assert "differ" in await err(day=DAY, at=dtime(13, 30))  # the agreed slot, not the requested 13:00
    assert "30 minutes" in await err(day=(now_utc() + timedelta(minutes=10)).astimezone(IST).date(),
                                     at=(now_utc() + timedelta(minutes=10)).astimezone(IST).time())
    assert "90 minutes" in await err(at=dtime(20, 0), fallback=dtime(22, 0))
    fk.open = False
    assert "closed" in await err(at=dtime(20, 0))
    fk.open = True
    await tb.add_booking(u, state="calling", kind="cancel", original_booking_id=orig.id)
    assert "under way" in await err(action="cancel")
    assert not fk.sent


async def test_propose_change_for_a_past_booking(fk):
    u = await make_user()
    soon = (now_utc() - timedelta(minutes=5)).astimezone(IST)
    _, item_id = await booked(u, local_date=soon.date())
    async with db.session() as s, s.begin():
        await s.execute(
            Booking.__table__.update().values(agent_time=f"{soon:%H:%M}", time=soon.time().replace(second=0))
        )
    out = await bookings.propose_change(u, item_id=item_id, action="cancel")
    assert "passed" in out["error"]


# --- cancel --------------------------------------------------------------------------------------


async def test_cancel_confirmed(fk):
    u = await make_user()
    orig, item_id = await booked(u, reference="A47")
    out = await bookings.propose_change(u, item_id=item_id, action="cancel")
    assert out["status"] == "waiting_for_user_approval"
    _, text, buttons = fk.sent[0]
    assert text.startswith("approval.cancel_ask") and f"date={DAY}" in text and "time=13:30" in text
    assert [cb for _, cb in buttons[0]] == [f"bk:{out['booking_id']}:y", f"bk:{out['booking_id']}:n"]
    assert [label.split(":")[0] for label, _ in buttons[0]] == ["approval.call_yes", "approval.call_no"]

    cfg = await approve_and_dial(fk, u, out)
    av = cfg["agent_variables"]
    assert (av["call_purpose"], av["booking_time"], av["original_time"]) == ("cancel", "1:30 PM", "1:30 PM")
    assert av["original_date"] == av["booking_date"] == f"{DAY:%A} {DAY.day} {DAY:%B}"
    assert av["original_reference"] == "A47"
    assert cfg["app_overrides"]["initial_bot_message"] == (
        "Hello, I'm an AI assistant calling on behalf of a customer, Asha. "
        f"I'd like to cancel a booking for a table for 2 people on {av['booking_date']} at 1:30 PM. "
        "Could you help with that?"
    )
    change = await tb.get(out["booking_id"])
    assert (change.kind, change.original_booking_id, change.state) == ("cancel", orig.id, "calling")

    fk.prism = {"outcome": {"probabilities": {"confirmed": 0.96}}}
    await tb.deliver(change, tb.body(agreed=""))
    assert set(fk.prism_calls[0][1]) == {"outcome"}
    assert "cancelled" in fk.prism_calls[0][1]["outcome"]["instructions"]
    assert (await tb.get(change.id)).state == "confirmed"
    o = await tb.get(orig.id)
    assert (o.state, o.state_reason) == ("cancelled", "cancelled_by_phone")
    assert (await item(item_id)).status == "cancelled"
    assert fk.sent[-1][1].startswith("booking.cancelled_by_phone") and fk.sent[-1][2] is None


async def test_cancel_prism_unsure_keeps_the_booking(fk):
    u = await make_user()
    orig, item_id, change = await change_calling(u, "cancel", time=dtime(13, 30), fallback_time=None)
    fk.prism = {"outcome": {"probabilities": {"confirmed": 0.6}}}
    await tb.deliver(change, tb.body(agreed=""))
    assert (await tb.get(change.id)).state == "unclear"
    assert (await tb.get(orig.id)).state == "confirmed" and (await item(item_id)).status == "booked"
    assert fk.sent[-1][1].startswith("change.unclear") and fk.sent[-1][2] is None


async def test_cancel_may_call_inside_the_30_minute_lead(fk):
    u = await make_user()
    soon = (now_utc() + timedelta(minutes=10)).astimezone(IST)
    orig, _ = await booked(u)
    change = await tb.add_booking(
        u, state="approved", kind="cancel", original_booking_id=orig.id, local_date=soon.date(),
        time=soon.time().replace(second=0, microsecond=0), fallback_time=None,
    )
    await bookings.place_call(u, change)
    assert (await tb.get(change.id)).state == "calling"


# --- move ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("agreed", ["20:00", "20:30"])
async def test_move_confirmed(fk, agreed):
    u = await make_user()
    orig, item_id = await booked(u)
    out = await bookings.propose_change(
        u, item_id=item_id, action="move", day=NEW_DAY, at=dtime(20, 0), fallback=dtime(20, 30)
    )
    text = fk.sent[0][1]
    assert text.startswith("approval.move_ask") and f"old_date={DAY}" in text and "old_time=13:30" in text
    assert f"date={NEW_DAY}" in text and "time=20:00" in text and "approval.fallback" in text

    cfg = await approve_and_dial(fk, u, out)
    av = cfg["agent_variables"]
    assert (av["call_purpose"], av["original_time"], av["booking_time"], av["fallback_time"]) == (
        "reschedule", "1:30 PM", "8 PM", "8:30 PM"
    )
    assert av["original_date"] == f"{DAY:%A} {DAY.day} {DAY:%B}"
    assert av["booking_date"] == f"{NEW_DAY:%A} {NEW_DAY.day} {NEW_DAY:%B}"
    assert cfg["app_overrides"]["initial_bot_message"] == (
        "Hello, I'm an AI assistant calling on behalf of a customer, Asha. I'd like to move a booking for a "
        f"table for 2 people from {av['original_date']} at 1:30 PM to {av['booking_date']} at 8 PM. "
        "Is that possible?"
    )

    change = await tb.get(out["booking_id"])
    fk.prism = tb.prism_says(0.95, f"t_{agreed.replace(':', '')}", 0.93)
    await tb.deliver(change, tb.body(agreed=agreed))
    assert fk.prism_calls[0][0]["booking"]["moving_from"] == {"date": DAY.isoformat(), "time": "13:30"}
    change = await tb.get(change.id)
    assert change.state == "confirmed" and change.plan_item_id
    new = await item(change.plan_item_id)
    starts = new.starts_at.astimezone(IST)
    assert (new.status, new.title, starts.date(), f"{starts:%H:%M}") == (
        "booked", "Anniversary dinner", NEW_DAY, agreed
    )
    o = await tb.get(orig.id)
    assert (o.state, o.state_reason) == ("cancelled", "rescheduled")
    assert (await item(item_id)).status == "cancelled"
    assert fk.sent[-1][1].startswith("booking.moved_by_phone") and f"time={agreed}" in fk.sent[-1][1]
    # The moved table can itself be moved or cancelled later.
    again = await bookings.propose_change(u, item_id=new.id, action="cancel")
    assert again["status"] == "waiting_for_user_approval"


async def test_move_at_an_unapproved_time_keeps_the_booking(fk):
    u = await make_user()
    orig, item_id, change = await change_calling(
        u, "reschedule", local_date=NEW_DAY, time=dtime(20, 0), fallback_time=None
    )
    await tb.deliver(change, tb.body(agreed="21:00"))
    assert (await tb.get(change.id)).state == "unclear" and not fk.prism_calls
    assert (await tb.get(orig.id)).state == "confirmed" and (await item(item_id)).status == "booked"
    assert fk.sent[-1][1].startswith("change.unclear") and fk.sent[-1][2] is None


@pytest.mark.parametrize(
    "kind, result, key",
    [
        ("reschedule", {"outcome": "declined", "agreed": ""}, "change.declined"),
        ("cancel", {"outcome": "declined", "agreed": ""}, "change.declined"),
        ("reschedule", {"status": "no_answer"}, "change.not_reached"),
        ("cancel", {"outcome": "call_back_later", "agreed": ""}, "change.unclear"),
    ],
)
async def test_failed_change_keeps_the_booking(fk, kind, result, key):
    u = await make_user()
    orig, item_id, change = await change_calling(u, kind, local_date=NEW_DAY, time=dtime(20, 0))
    await tb.deliver(change, tb.body(**result))
    assert (await tb.get(orig.id)).state == "confirmed" and (await item(item_id)).status == "booked"
    text, buttons = fk.sent[-1][1:]
    assert text.startswith(key) and f"phone={tb.PHONE}" in text and buttons is None
    await bookings.on_alternative_tap(u, change.id, 1)
    assert not fk.planner  # nothing to "try another place" for


async def test_change_refused_at_the_gate(fk, monkeypatch):
    monkeypatch.setattr(bookings.get_settings(), "calls_enabled", False)
    u = await make_user()
    orig, item_id = await booked(u)
    change = await tb.add_booking(u, state="approved", kind="cancel", original_booking_id=orig.id)
    await bookings.place_call(u, change)
    assert (await tb.get(change.id)).state == "not_called" and not tb.dials(fk)
    assert fk.edits[-1][2].startswith("change.not_called") and fk.edits[-1][3] is None
    assert (await tb.get(orig.id)).state == "confirmed"


# --- the plan tools ------------------------------------------------------------------------------


async def test_remove_booked_item_via_tool_does_not_cancel_it(fk):
    u = await make_user()
    orig, item_id = await booked(u)
    out, is_error = await tools.dispatch(u, "remove_plan_item", {"item_id": item_id})
    assert is_error and "propose_booking_change" in out
    assert (await item(item_id)).status == "booked" and (await tb.get(orig.id)).state == "confirmed"
    async with db.session() as s:
        assert (await s.execute(select(Booking).where(Booking.kind != "book"))).first() is None
    assert not fk.sent
