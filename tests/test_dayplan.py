"""Plan items, clashes and the day plan, with Telegram, i18n and Sarvam faked."""

from datetime import date, timedelta
from datetime import time as dtime
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import select, update

from app import db, i18n, plan, sarvam, telegram
from app.db import Booking, Event, Place, PlanItem, User
from app.ist import now_utc
from tests.conftest import make_user

DAY = date(2027, 1, 10)


@pytest.fixture
def fakes(monkeypatch):
    calls = []

    async def t(key, lang, script, **v):
        return key + "|" + ",".join(f"{k}={x}" for k, x in sorted(v.items()))

    async def send_message(chat_id, text, buttons=None):
        calls.append(("text", text))
        return 1

    async def speak(text, lang):
        calls.append(("speak", text))
        return b"ogg"

    async def send_voice(chat_id, ogg, caption=None):
        calls.append(("voice", ogg))
        return 2

    monkeypatch.setattr(i18n, "t", t)
    monkeypatch.setattr(i18n, "fmt_date", lambda d, lang: d.isoformat())
    monkeypatch.setattr(telegram, "send_message", send_message)
    monkeypatch.setattr(telegram, "send_voice", send_voice)
    monkeypatch.setattr(sarvam, "speak", speak)
    return calls


async def _place(pid="p1", name="Toit", phone="+918000000001"):
    async with db.session() as s, s.begin():
        s.add(Place(place_id=pid, name=name, phone_e164=phone))


async def _booking(user, pid="p1", state="confirmed", t=dtime(19, 0)):
    async with db.session() as s, s.begin():
        b = Booking(
            user_id=user.id,
            place_id=pid,
            party_size=2,
            local_date=DAY,
            time=t,
            customer_name="Asha",
            state=state,
            expires_at=now_utc(),
            dialled_number="+918000000009",
        )
        s.add(b)
        await s.flush()
        return b


async def test_save_defaults_and_get_items():
    user = await make_user()
    await plan.save_item(user, title="Haircut", kind="haircut", day=DAY, start=dtime(10, 0))
    r = await plan.save_item(user, title="Lunch", kind="meal", day=DAY, start=dtime(13, 0))
    await plan.save_item(user, title="Errand", kind="errand", day=DAY, start=dtime(23, 30))
    await plan.save_item(
        user, title="Tomorrow", kind="other", day=DAY + timedelta(days=1), start=dtime(0, 15)
    )
    items = await plan.get_items(user, DAY, DAY)
    assert [(i["title"], i["start"], i["end"]) for i in items] == [
        ("Haircut", "10:00", "10:45"),
        ("Lunch", "13:00", "14:30"),
        ("Errand", "23:30", "00:30"),
    ]
    assert items[1]["item_id"] == r["item_id"] and items[1]["booked"] is False
    # Stored in UTC: 10:00 IST is 04:30 UTC.
    async with db.session() as s:
        first = await s.scalar(select(PlanItem).order_by(PlanItem.id))
    assert (first.starts_at.hour, first.starts_at.minute) == (4, 30)
    # Another user's items are invisible.
    other = await make_user(222)
    assert await plan.get_items(other, DAY, DAY) == []
    assert await plan.remove_item(other, r["item_id"]) == {"error": "not_found"}


async def test_clashes_overlap_and_travel_gap():
    user = await make_user()
    a = await plan.save_item(
        user, title="Haircut", kind="haircut", day=DAY, start=dtime(17, 0), place_name="Salon"
    )
    assert a["clashes"] == []
    # Starts 15 minutes after the haircut ends, somewhere else: a clash.
    b = await plan.save_item(
        user, title="Dinner", kind="meal", day=DAY, start=dtime(18, 0), place_name="Toit"
    )
    assert [c["item_id"] for c in b["clashes"]] == [a["item_id"]]
    # Same place, right after: fine.
    c = await plan.save_item(
        user, title="Dessert", kind="other", day=DAY, start=dtime(19, 30), place_name="Toit"
    )
    assert c["clashes"] == []
    # Overlap with the dinner.
    d = await plan.save_item(
        user, title="Call", kind="other", day=DAY, start=dtime(18, 30), end=dtime(18, 45)
    )
    assert {x["item_id"] for x in d["clashes"]} == {b["item_id"]}
    # Moving it away clears the clash; the update keeps the ID.
    d2 = await plan.save_item(
        user, title="Call", kind="other", day=DAY, start=dtime(21, 0), item_id=d["item_id"]
    )
    assert d2 == {"item_id": d["item_id"], "clashes": []}


async def test_booked_item_only_title_changes_and_remove_refuses():
    user = await make_user()
    await _place()
    booking = await _booking(user)
    planned = await plan.save_item(
        user, title="Dinner for 2", kind="meal", day=DAY, start=dtime(19, 0), place_id="p1"
    )
    item_id = await plan.add_booked_item(booking, dtime(19, 30))
    assert await plan.add_booked_item(booking, dtime(19, 30)) == item_id  # retry-safe
    items = await plan.get_items(user, DAY, DAY)
    assert [(i["item_id"], i["title"], i["start"], i["place_name"], i["booked"]) for i in items] == [
        (item_id, "Dinner for 2", "19:30", "Toit", True)
    ]
    async with db.session() as s:
        assert (await s.get(PlanItem, planned["item_id"])).status == "cancelled"

    moved = await plan.save_item(
        user, title="Dinner", kind="meal", day=DAY, start=dtime(20, 0), item_id=item_id
    )
    assert moved == {"error": plan.BOOKED}
    renamed = await plan.save_item(
        user, title="Anniversary dinner", kind="meal", day=DAY, start=dtime(19, 30), item_id=item_id
    )
    assert renamed["item_id"] == item_id
    assert (await plan.get_items(user, DAY, DAY))[0]["title"] == "Anniversary dinner"

    # Removing an upcoming booked table never cancels it silently: that takes propose_booking_change.
    assert await plan.remove_item(user, item_id) == {"error": plan.BOOKED}
    assert len(await plan.get_items(user, DAY, DAY)) == 1


async def test_remove_plain_item_and_past_booked_item():
    user = await make_user()
    await _place(phone=None)
    plain = await plan.save_item(user, title="Walk", kind="other", day=DAY, start=dtime(7, 0))
    assert await plan.remove_item(user, plain["item_id"]) == {"removed": True}
    booking = await _booking(user)
    item_id = await plan.add_booked_item(booking, dtime(19, 0))
    assert (await plan.get_items(user, DAY, DAY))[0]["title"] == "Toit"
    async with db.session() as s, s.begin():  # once its time has passed, a booked item can be removed
        await s.execute(update(PlanItem).where(PlanItem.id == item_id).values(starts_at=now_utc()))
    assert await plan.remove_item(user, item_id) == {"removed": True}
    assert await plan.remove_item(user, item_id) == {"error": "not_found"}


async def test_send_day_plan_text_voice_and_mark_sent(fakes):
    user = await make_user(lang="hi-IN", script="Deva")
    await _place()
    await plan.save_item(user, title="Haircut", kind="haircut", day=DAY, start=dtime(10, 0))
    item_id = await plan.add_booked_item(await _booking(user), dtime(17, 30))
    assert item_id
    await plan.send_day_plan(user, DAY, mark_sent=True)
    assert fakes[0] == (
        "text",
        "plan.header|date=2027-01-10\n\n10:00  Haircut\n17:30  Toit\n    plan.booked_line|",
    )
    assert fakes[1] == (
        "speak",
        "plan.voice_intro|date=2027-01-10\n10:00  Haircut\n17:30  Toit\n    plan.booked_line|",
    )
    assert fakes[2] == ("voice", b"ogg")
    async with db.session() as s:
        assert (await s.get(User, user.id)).last_plan_date == DAY


async def test_send_day_plan_empty_no_voice_language_and_tts_failure(fakes, monkeypatch):
    user = await make_user(lang="as-IN")  # Assamese: text only, no Bulbul voice
    await plan.send_day_plan(user, DAY, mark_sent=False)
    assert fakes == [("text", "plan.empty|date=2027-01-10")]
    async with db.session() as s:
        assert (await s.get(User, user.id)).last_plan_date is None

    async def broken(text, lang):
        raise RuntimeError("bulbul down")

    monkeypatch.setattr(sarvam, "speak", broken)
    fakes.clear()
    hindi = await make_user(222, lang="hi-IN")
    await plan.send_day_plan(hindi, DAY, mark_sent=True)  # must not raise
    assert fakes == [("text", "plan.empty|date=2027-01-10")]
    assert hindi.last_plan_date == DAY


def test_voice_text_is_cut_at_a_line():
    text = "\n".join(["x" * 99] * 40)
    cut = plan._fit(text)
    assert len(cut) <= plan.VOICE_MAX_CHARS and cut.endswith("x")


async def test_day_plan_shows_the_reference_and_generic_line(fakes):
    user = await make_user()
    await _place()
    booking = await _booking(user)
    async with db.session() as s, s.begin():
        await s.execute(update(Booking).values(reference="A47", service="a haircut"))
        booking = await s.get(Booking, booking.id)
    await plan.add_booked_item(booking, dtime(17, 30))
    await plan.send_day_plan(user, DAY, mark_sent=False)
    assert fakes[0] == (
        "text",
        "plan.header|date=2027-01-10\n\n17:30  Haircut at Toit"
        "\n    plan.booked_line_any| · booking.reference|ref=A47",
    )


# --- reminders -----------------------------------------------------------------------------------


async def _item(user, minutes, status="planned", title="Lunch"):
    async with db.session() as s, s.begin():
        item = PlanItem(user_id=user.id, title=title, kind="meal", status=status, place_name="Toit",
                        starts_at=now_utc() + timedelta(minutes=minutes))
        s.add(item)
        await s.flush()
        return item


async def test_reminders_queue_items_starting_soon_once():
    user = await make_user()
    soon = await _item(user, 20)
    await _item(user, 120, title="Later")
    await _item(user, 10, status="cancelled", title="Off")
    await _item(user, -5, title="Started")
    assert await plan.enqueue_reminders() == 1
    assert await plan.enqueue_reminders() == 0  # same item, same time: not queued twice
    async with db.session() as s:
        ev = (await s.scalars(select(Event).where(Event.kind == "reminder"))).one()
    assert ev.payload["item_id"] == soon.id and ev.user_id == user.id


async def test_reminder_sends_text_and_voice_and_skips_moved_items(fakes):
    user = await make_user()
    item = await _item(user, 20)
    ev = NS(user_id=user.id, payload={"item_id": item.id, "starts_at": item.starts_at.isoformat()})
    await plan.handle_reminder(ev)
    assert [k for k, _ in fakes] == ["text", "speak", "voice"]
    assert "reminder.soon|minutes=20" in fakes[0][1] and "Lunch (Toit)" in fakes[0][1]

    fakes.clear()
    async with db.session() as s, s.begin():
        await s.execute(update(PlanItem).where(PlanItem.id == item.id)
                        .values(starts_at=item.starts_at + timedelta(hours=1)))
    await plan.handle_reminder(ev)  # moved: the old reminder says nothing
    assert fakes == []
