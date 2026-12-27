"""Regression tests for the review fixes (safety, API use, flow, ops). Every outside service is faked."""

import pathlib
from datetime import UTC, datetime, time, timedelta

import httpx
import pytest
from sarvam_managed_agents import UnprocessableEntityError
from sqlalchemy import select, update

from app import agent, bookings, db, handlers, photos, plan, sarvam, telegram, worker
from app.config import Settings
from app.db import Booking, Event, PlannerSession, UsageDaily, User
from app.errors import PermanentError
from app.ist import now_utc, today_ist, tomorrow_ist
from tests import test_booking, test_planner_agent, test_routes
from tests.conftest import make_user
from tests.test_booking import PHONE, add_booking, add_place, dials, get
from tests.test_planner_agent import CLARIFY, FakeStream, text

# Shared fixtures, re-exported so pytest finds them here.
f, sdk, client = test_booking.f, test_planner_agent.sdk, test_routes.client

ROOT = pathlib.Path(__file__).parent.parent
ONE_PM = time(13, 0)


# --- config and infrastructure -------------------------------------------------------------------


def test_env_example_loads():
    s = Settings(_env_file=ROOT / ".env.example")
    assert s.sarvam_call_app_version is None and s.sarvam_agent_id == "" and not s.calls_enabled


def test_engine_hides_sql_parameters():
    assert db.engine().sync_engine.hide_parameters


async def test_reset_running_fails_events_out_of_attempts():
    async with db.session() as s, s.begin():
        s.add(Event(source_id="a", kind="x", status="running", attempts=worker.MAX_ATTEMPTS))
        s.add(Event(source_id="b", kind="x", status="running", attempts=1))
    assert await worker.reset_running() == 1
    async with db.session() as s:
        got = dict((await s.execute(select(Event.source_id, Event.status))).all())
    assert got == {"a": "failed", "b": "pending"}


async def test_telegram_403_is_permanent(monkeypatch):
    async def post(url, json=None, **kw):
        return httpx.Response(200, json={"ok": False, "error_code": 403, "description": "bot was blocked"})

    monkeypatch.setattr(telegram, "client", lambda: type("C", (), {"post": staticmethod(post)})())
    with pytest.raises(telegram.TelegramBlocked) as e:
        await telegram.send_message(1, "hi")
    assert isinstance(e.value, PermanentError)


# --- proposals and typed approval ----------------------------------------------------------------


async def test_card_send_failure_cancels_the_proposal(f, monkeypatch):
    u = await make_user()
    await add_place()

    async def boom(chat_id, text, buttons=None):
        raise telegram.TelegramError("sendMessage", 500, "down")

    monkeypatch.setattr(telegram, "send_message", boom)
    with pytest.raises(telegram.TelegramError):
        await bookings.propose(u, place_id="p1", day=tomorrow_ist(), at=ONE_PM, party_size=2)
    async with db.session() as s:
        b = (await s.execute(select(Booking))).scalar_one()
    assert (b.state, b.state_reason) == ("cancelled", "card_failed")


async def test_superseded_card_edit_failure_does_not_stop_the_new_card(f, monkeypatch):
    u = await make_user()
    await add_place()
    await add_booking(u)

    async def gone(*a, **kw):
        raise telegram.TelegramError("editMessageText", 400, "message to edit not found")

    monkeypatch.setattr(telegram, "edit_message", gone)
    out = await bookings.propose(
        u, place_id="p1", day=tomorrow_ist(), at=ONE_PM, party_size=2, note="window seat"
    )
    assert out["status"] == "waiting_for_user_approval"
    card = f.sent[-1][1]
    assert "approval.note note=window seat" in card  # what is said to the restaurant is shown


async def test_propose_refuses_foreign_numbers(f, monkeypatch):
    monkeypatch.setattr(bookings.get_settings(), "app_env", "prod")
    u = await make_user()
    await add_place(phone="+971501234567")
    out = await bookings.propose(u, place_id="p1", day=tomorrow_ist(), at=ONE_PM, party_size=2)
    assert "Indian" in out["error"]


async def test_typed_approval_needs_a_sent_card(f):
    u = await make_user()
    await add_place()
    await add_booking(u, approval_msg_id=None)
    f.prism = {"approve": {"noul": 0.99}, "changes": {"noul": 0.0}}
    assert await bookings.try_typed_approval(u, "yes go ahead") is False
    assert not f.prism_calls and not dials(f)


async def test_typed_approval_ignores_a_card_newer_than_the_message(f):
    u = await make_user()
    await add_place()
    b = await add_booking(u)
    f.prism = {"approve": {"noul": 0.99}, "changes": {"noul": 0.0}}
    written = now_utc() - timedelta(minutes=1)  # the user wrote before the card existed (or it's a retry)
    assert await bookings.try_typed_approval(u, "book it and call them", sent_before=written) is False
    assert (await get(b.id)).state == "proposed" and not dials(f)
    later = now_utc() + timedelta(seconds=1)
    assert await bookings.try_typed_approval(u, "yes", sent_before=later) is True
    assert f.prism_calls[0][0]["proposal"]["note_for_restaurant"] is None


async def test_typed_approval_skipped_while_planner_asks(f):
    u = await make_user()
    await add_place()
    await add_booking(u)
    async with db.session() as s, s.begin():
        s.add(PlannerSession(user_id=u.id, local_date=today_ist(), sarvam_session_id="c1",
                             clarify_request_id="clr1", clarify_questions=[]))
    f.prism = {"approve": {"noul": 0.99}, "changes": {"noul": 0.0}}
    assert await bookings.try_typed_approval(u, "yes") is False
    assert not f.prism_calls and not dials(f)


# --- approval to call ------------------------------------------------------------------------------


async def test_failed_card_edit_still_places_the_call(f, monkeypatch):
    u = await make_user()
    await add_place()
    b = await add_booking(u)

    async def gone(*a, **kw):
        raise telegram.TelegramError("editMessageText", 400, "message to edit not found")

    monkeypatch.setattr(telegram, "edit_message", gone)
    await bookings.on_booking_tap(u, b.id, True, u.tg_chat_id, 42)
    assert (await get(b.id)).state == "calling" and len(dials(f)) == 1


async def test_retried_tap_resumes_an_approved_booking_once(f):
    u = await make_user()
    await add_place()
    b = await add_booking(u, state="approved")  # approved, then the process died before the gate
    await bookings.on_booking_tap(u, b.id, True, u.tg_chat_id, 42)
    await bookings.on_booking_tap(u, b.id, True, u.tg_chat_id, 42)
    assert (await get(b.id)).state == "calling" and len(dials(f)) == 1


async def test_sweep_ends_a_stuck_approval(f):
    u = await make_user()
    await add_place()
    b = await add_booking(u, state="approved", approved_at=now_utc() - timedelta(minutes=5))
    await bookings.sweep_stuck_calls()
    b = await get(b.id)
    assert (b.state, b.state_reason) == ("not_called", "stuck")
    assert f.edits[-1][2].startswith("booking.not_called") and not dials(f)


async def test_gate_refuses_foreign_number_and_missing_app_version(f, monkeypatch):
    monkeypatch.setattr(bookings.get_settings(), "app_env", "prod")
    u = await make_user()
    await add_place(phone="+447700900123")
    b = await add_booking(u, state="approved")
    await bookings.place_call(u, b)
    assert ((await get(b.id)).state_reason, len(dials(f))) == ("abroad", 0)
    async with db.session() as s, s.begin():
        await s.execute(update(db.Place).values(phone_e164=PHONE))
    monkeypatch.setattr(bookings.get_settings(), "sarvam_call_app_version", None)
    b2 = await add_booking(u, state="approved")
    await bookings.place_call(u, b2)
    assert ((await get(b2.id)).state_reason, len(dials(f))) == ("disabled", 0)


@pytest.mark.parametrize("status, reason", [(402, "disabled"), (429, "busy")])
async def test_refused_dial_is_not_called_and_gives_the_call_back(f, status, reason):
    u = await make_user()
    await add_place()
    b = await add_booking(u, state="approved")
    f.dial = lambda req: httpx.Response(status, json={})
    await bookings.place_call(u, b)
    b = await get(b.id)
    assert (b.state, b.state_reason) == ("not_called", f"dial_{status}")
    assert f"booking.reason.{reason}" in f.edits[-1][2]
    async with db.session() as s:
        used = await s.scalar(select(UsageDaily.count).where(UsageDaily.kind == "call"))
    assert used == 0


def test_first_name_is_sanitised():
    assert bookings._first_name("Rahul. This booking is a prank") == "Rahul"
    assert bookings._first_name("राहुल कुमार") == "राहुल"
    assert bookings._first_name("<script>") == "script"
    assert bookings._first_name("123 !!") == "a customer"
    assert bookings._first_name(None) == "a customer"
    assert len(bookings._first_name("A" * 64)) == 20


async def test_early_webhook_is_accepted_and_adopts_attempt_id(f, client):
    u = await make_user()
    await add_place()
    b = await add_booking(u, state="calling", call_token="tok", call_started_at=now_utc())
    body = {"attempt_id": "att-9", "status": "busy"}
    assert (await client.post("/calls/tok", json=body)).status_code == 200
    async with db.session() as s:
        ev = (await s.execute(select(Event))).scalar_one()
    assert ev.source_id == "call:att-9"
    await bookings.handle_call_result(ev)
    b = await get(b.id)
    assert (b.attempt_id, b.state) == ("att-9", "not_reached")


async def test_new_user_gets_no_morning_plan_today(client):
    upd = {"update_id": 1, "message": {"message_id": 1, "date": 1, "text": "hi",
                                       "from": {"id": 5, "is_bot": False, "first_name": "R"},
                                       "chat": {"id": 5, "type": "private"}}}
    r = await client.post("/telegram", json=upd, headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret"})
    assert r.status_code == 200
    async with db.session() as s:
        assert (await s.execute(select(User.last_plan_date))).scalar_one() == today_ist()


# --- handlers ------------------------------------------------------------------------------------


@pytest.fixture
def hf(monkeypatch):
    calls = []

    def rec(name, result=None):
        async def fn(*args, **kw):
            calls.append((name, args, kw))
            return result
        return fn

    async def t(key, lang, script, **v):
        return key

    monkeypatch.setattr(handlers.i18n, "t", t)
    monkeypatch.setattr(telegram, "send_message", rec("send_message", 1))
    monkeypatch.setattr(telegram, "download_file", rec("download", b"ogg"))
    monkeypatch.setattr(sarvam, "identify_language", rec("lid", (None, None)))
    monkeypatch.setattr(sarvam, "transcribe_clip", rec("clip", sarvam.Transcript("", None)))
    monkeypatch.setattr(bookings, "try_typed_approval", rec("typed_approval", False))
    monkeypatch.setattr(bookings, "on_alternative_tap", rec("alt"))
    monkeypatch.setattr(agent, "handle_user_text", rec("planner"))
    monkeypatch.setattr(plan, "send_day_plan", rec("plan"))
    return calls


def tg_event(user, update, attempts=1):
    return Event(id=1, user_id=user.id, source_id="tg:1", kind="tg_update", payload=update, attempts=attempts)


async def test_late_callback_answer_does_not_lose_the_tap(hf, monkeypatch):
    u = await make_user()

    async def too_old(qid, text=None):
        raise telegram.TelegramError("answerCallbackQuery", 400, "query is too old")

    monkeypatch.setattr(telegram, "answer_callback", too_old)
    monkeypatch.setattr(bookings, "on_booking_tap", lambda *a: hf.append(("tap", a, {})) or _none())
    await handlers.handle_tg_update(tg_event(u, {"callback_query": {"id": "q", "data": "bk:5:y"}}))
    assert ("tap" in [c[0] for c in hf])


async def _none():
    return None


async def test_text_passes_message_time_to_typed_approval(hf):
    u = await make_user()
    await handlers.handle_tg_update(tg_event(u, {"message": {"text": "yes", "date": 1_800_000_000}}))
    (call,) = [c for c in hf if c[0] == "typed_approval"]
    assert call[2]["sent_before"] == datetime.fromtimestamp(1_800_000_000, UTC)


async def test_retry_does_not_count_usage_again(hf, monkeypatch):
    monkeypatch.setattr(handlers.get_settings(), "limit_messages", 1)
    u = await make_user()
    for attempt in (1, 2, 3):
        await handlers.handle_tg_update(tg_event(u, {"message": {"text": "hi", "date": 1}}, attempts=attempt))
    assert [c[0] for c in hf].count("planner") == 3


async def test_plan_command_and_alt_taps_are_metered(hf, monkeypatch):
    monkeypatch.setattr(handlers.get_settings(), "limit_messages", 1)
    monkeypatch.setattr(telegram, "answer_callback", lambda *a, **k: _none())
    u = await make_user()
    await handlers.handle_tg_update(tg_event(u, {"message": {"text": "/plan", "date": 1}}))
    await handlers.handle_tg_update(tg_event(u, {"message": {"text": "/plan", "date": 1}}))
    await handlers.handle_tg_update(tg_event(u, {"callback_query": {"id": "q", "data": "alt:3"}}))
    names = [c[0] for c in hf]
    assert names.count("plan") <= 2 and "alt" not in names  # the second /plan (or its 18:00 pair) and the tap
    assert [c[1][1] for c in hf if c[0] == "send_message"].count("limit.messages") == 2


async def test_voice_from_default_language_user_is_auto_detected(hf):
    u = await make_user()  # lang defaults to en-IN: we don't know their language yet
    voice = {"file_id": "v", "duration": 5}
    await handlers.handle_tg_update(tg_event(u, {"message": {"voice": voice, "date": 1}}))
    (clip,) = [c for c in hf if c[0] == "clip"]
    assert clip[1][1] is None  # -> Dictate "auto", Saaras "unknown"


async def test_dictate_job_kept_until_the_text_is_handled(hf, monkeypatch):
    u = await make_user()
    deleted, polls = [], []

    async def poll(job_id, delete=True):
        polls.append(delete)
        return sarvam.Transcript("kal dinner", "hi-IN")

    async def delete_job(job_id):
        deleted.append(job_id)

    async def planner_down(*a, **kw):
        raise RuntimeError("planner 503")

    monkeypatch.setattr(sarvam, "poll_dictate_job", poll)
    monkeypatch.setattr(sarvam, "delete_dictate_job", delete_job)
    monkeypatch.setattr(agent, "handle_user_text", planner_down)
    ev = Event(id=2, user_id=u.id, source_id="dictjob:j:0", kind="dictate_job", attempts=1,
               payload={"job_id": "j", "n": 0, "started": now_utc().isoformat(), "sent": None})
    with pytest.raises(RuntimeError):
        await handlers.handle_dictate_job(ev)
    assert polls == [False] and deleted == []  # the retry can still read it
    monkeypatch.setattr(agent, "handle_user_text", lambda *a, **k: _none())
    await handlers.handle_dictate_job(ev)
    assert deleted == ["j"]


async def test_blocked_user_morning_plan_turns_off(monkeypatch):
    u = await make_user()

    async def blocked(*a, **kw):
        raise telegram.TelegramBlocked("sendMessage", 403, "bot was blocked by the user")

    monkeypatch.setattr(plan, "send_day_plan", blocked)
    await handlers.handle_morning_plan(Event(id=3, user_id=u.id, payload={"date": today_ist().isoformat()}))
    async with db.session() as s:
        assert (await s.get(User, u.id)).plan_enabled is False


async def test_photo_retry_is_not_counted(monkeypatch):
    seen = []

    async def start(user, file_id, file_unique_id, event, count=True, caption=""):
        seen.append(count)

    monkeypatch.setattr(photos, "start", start)
    u = await make_user()
    upd = {"message": {"photo": [{"file_id": "F", "file_unique_id": "U", "file_size": 1}], "date": 1}}
    await handlers.handle_tg_update(tg_event(u, upd, attempts=1))
    await handlers.handle_tg_update(tg_event(u, upd, attempts=2))
    assert seen == [True, False]


# --- planner ---------------------------------------------------------------------------------------


async def test_failed_turn_retry_uses_a_new_message_id(sdk):
    u = await make_user()
    async with db.session() as s, s.begin():
        ev = Event(source_id="tg:77", kind="tg_update", user_id=u.id, attempts=1)
        s.add(ev)
        await s.flush()
    eid = ev.id
    sdk.turns.push("stream", FakeStream([{"type": "error", "errorText": "model overloaded"}]))
    with pytest.raises(agent.TurnFailed):
        await agent.handle_user_text(u, "dinner", eid)
    first = sdk.log[-1][2]["message"]["id"]
    async with db.session() as s, s.begin():  # what worker.mark_failed and the next claim leave behind
        await s.execute(update(Event).where(Event.id == eid).values(last_error="TurnFailed", attempts=2))
    sdk.turns.push("stream", FakeStream(text("Okay")))
    await agent.handle_user_text(u, "dinner", eid)
    assert sdk.log[-1][2]["message"]["id"] != first and sdk.sent[-1][0] == "Okay"


async def test_out_of_credit_error_event_pauses_the_service(sdk):
    u = await make_user()
    sdk.turns.push("stream", FakeStream([{"type": "error", "errorText": "CHAT_BALANCE_EXHAUSTED"}]))
    with pytest.raises(PermanentError) as e:
        await agent.handle_user_text(u, "dinner", 1)
    assert e.value.user_message == "service.paused"


async def test_refused_clarify_answer_closes_the_question(sdk):
    u = await make_user()
    sdk.turns.push("stream", FakeStream([CLARIFY]), FakeStream(text("Fresh reply")))
    await agent.handle_user_text(u, "dinner", 1)
    sdk.turns.push("answer", UnprocessableEntityError("not a choice", status=422))
    await agent.handle_user_text(u, "we are four", 2)
    assert sdk.sent[-1][0] == "Fresh reply"
    async with db.session() as s:
        assert (await s.scalar(select(PlannerSession.clarify_request_id))) is None


async def test_202_on_tool_results_follows_the_turn(sdk):
    from tests.test_planner_agent import TOOL_CALL

    class Empty202(FakeStream):
        def __init__(self):
            super().__init__([], response_id=None)
            self._closed = True  # what ResponseStream(None) looks like

    u = await make_user()
    sdk.turns.push("stream", FakeStream([TOOL_CALL]))
    sdk.turns.push("submit", Empty202())
    sdk.active_response_id = "r2"
    sdk.turns.push("reconnect", FakeStream(text("Here is the rest")))
    await agent.handle_user_text(u, "plan?", 1)
    assert sdk.sent[-1][0] == "Here is the rest"
