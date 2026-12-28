"""Routes each event kind to the package that handles it (Foundation; docs/design.md §5, §6).

This is the glue between packages: commands, limits, language detection and voice-note routing live here;
the work itself is in agent, bookings, plan, photos and sarvam.
"""

import logging
import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select, update

from app import agent, bookings, db, dub, food, i18n, photos, plan, sarvam, telegram, worker
from app.config import get_settings
from app.db import Booking, Event, PlannerSession, User
from app.errors import PermanentError
from app.ist import now_ist, now_utc, today_ist

log = logging.getLogger("handlers")

CLIP_MAX_SECONDS = 29  # Telegram durations are whole seconds; Dictate clips stop at 30 s
DICTATE_JOB_MAX_WAIT = timedelta(minutes=2)
DICTATE_POLL = timedelta(seconds=5)


def register() -> None:
    worker.HANDLERS.update({
        "tg_update": handle_tg_update,
        "call_result": bookings.handle_call_result,
        "call_check": bookings.handle_call_check,
        "morning_plan": handle_morning_plan,
        "doc_job": photos.handle_doc_job,
        "dub_job": dub.handle_dub_job,
        "dictate_job": handle_dictate_job,
        "reminder": plan.handle_reminder,
    })
    worker.clock_jobs[:] = [plan.enqueue_reminders]
    worker.on_final_failure = tell_user_failed
    worker.delete_remote_session = agent.delete_remote_session
    worker.sweep_stuck_calls = bookings.sweep_stuck_calls


# --- helpers -------------------------------------------------------------------------------------


async def load_user(user_id: int | None) -> User:
    if user_id is None:
        raise PermanentError("event has no user")
    async with db.session() as s:
        user = await s.get(User, user_id)
    if user is None:
        raise PermanentError("user deleted")
    return user


async def say(user: User, key: str, buttons: telegram.Buttons | None = None, **values: object) -> int:
    text = await i18n.t(key, user.lang, user.script, **values)
    return await telegram.send_message(user.tg_chat_id, text, buttons)


async def over_limit(user: User, kind: str, amount: int, limit: int) -> bool:
    async with db.session() as s, s.begin():
        total = await db.bump_usage(s, user.id, today_ist(), kind, amount)
    return total > limit


def _first_attempt(event: Event) -> bool:
    """Usage is counted once per event, not again on each retry."""
    return (event.attempts or 0) <= 1


def _sent_at(msg: dict) -> datetime | None:
    """When the user sent this message (Telegram's whole-second `date`)."""
    return datetime.fromtimestamp(msg["date"], UTC) if msg.get("date") else None


async def tell_user_failed(event: Event, key: str) -> None:
    if event.user_id is None:
        return
    await say(await load_user(event.user_id), key)


# --- Telegram updates ----------------------------------------------------------------------------


async def handle_tg_update(event: Event) -> None:
    update_ = event.payload or {}
    user = await load_user(event.user_id)
    if cq := update_.get("callback_query"):
        await on_callback(user, cq, event)
        return
    msg = update_.get("message") or {}
    if voice := msg.get("voice"):
        await on_voice(user, voice, event, sent_at=_sent_at(msg))
    elif photo := msg.get("photo"):
        largest = max(photo, key=lambda p: p.get("file_size") or 0)
        await photos.start(
            user, largest["file_id"], largest["file_unique_id"], event, count=_first_attempt(event),
            caption=msg.get("caption") or "",
        )
    elif media := msg.get("video") or msg.get("video_note"):
        await food.on_video(user, media, msg.get("caption") or "", event, count=_first_attempt(event))
    elif media := msg.get("audio"):
        await dub.start(user, media, False, event, count=_first_attempt(event))
    elif (text := (msg.get("text") or "").strip()).startswith("/"):
        await on_command(user, text, event)
    elif text:
        await on_text(user, text, event, sent_at=_sent_at(msg))
    else:
        await say(user, "help")


async def on_text(
    user: User, text: str, event: Event, count: bool = True, sent_at: datetime | None = None
) -> None:
    """docs/design.md §6.1. `sent_at` is when the user sent the message: only a proposal that existed
    before then can be approved by it."""
    settings = get_settings()
    if count and _first_attempt(event) and await over_limit(user, "message", 1, settings.limit_messages):
        await say(user, "limit.messages")
        return
    if link := food.find_link(text):
        await food.on_link(user, link, event)
        return
    if len(text.split()) >= 3:
        await update_language(user, text)
    if sent_at is not None and await bookings.try_typed_approval(user, text, sent_before=sent_at):
        return
    await agent.handle_user_text(user, text, event.id)


async def update_language(user: User, text: str) -> None:
    if user.lang not in sarvam.CORE_LANGS:
        return  # language ID knows only the 11 core languages; it would misread Urdu or Konkani
    try:
        lang, script = await sarvam.identify_language(text)
    except Exception:  # noqa: BLE001 - keep the stored language if detection fails
        log.warning("language identification failed")
        return
    changes = {}
    if lang and lang in i18n.LANGUAGES and lang != user.lang:
        changes["lang"] = lang
    script = None if script is None else ("Latn" if script == "Latn" else "native")
    if script and script != user.script:
        changes["script"] = script
    if changes:
        async with db.session() as s, s.begin():
            await s.execute(update(User).where(User.id == user.id).values(**changes))
        for k, v in changes.items():
            setattr(user, k, v)


async def vocabulary(user: User) -> list[str]:
    """Words that help speech recognition: the user's area and the places they were last shown."""
    words = [user.area] if user.area else []
    async with db.session() as s:
        last = (
            await s.execute(
                select(db.Place.name)
                .join(db.Search, db.Place.place_id == db.Search.place_ids.any_())
                .where(db.Search.user_id == user.id)
                .order_by(db.Search.id.desc())
                .limit(3)
            )
        ).scalars().all()
    return words + list(last)


async def on_voice(user: User, voice: dict, event: Event, sent_at: datetime | None = None) -> None:
    """docs/design.md §6.10."""
    duration = int(voice.get("duration") or 0)
    if _first_attempt(event) and await over_limit(
        user, "voice_seconds", duration, get_settings().limit_voice_seconds
    ):
        await say(user, "limit.voice")
        return
    audio = await telegram.download_file(voice["file_id"])
    vocab = await vocabulary(user)
    # en-IN is also the default for a user we know nothing about, and a wrong code is not an error (the
    # audio is forced into it), so en-IN users get auto-detect; it detects English just as well.
    # shortcut: a hi-IN user sending a Tamil note is still forced to hi-IN; add a "language confirmed" column
    # if users switch languages often.
    lang = None if user.lang == "en-IN" else user.lang
    try:
        if duration <= CLIP_MAX_SECONDS:
            transcript = await sarvam.transcribe_clip(audio, lang, vocab)
        else:
            job_id = await sarvam.start_dictate_job(audio, lang, vocab, key=event.source_id)
            async with db.session() as s, s.begin():
                await worker.enqueue(
                    s, source_id=f"dictjob:{job_id}:0", kind="dictate_job", user_id=user.id,
                    payload={"job_id": job_id, "n": 0, "started": now_utc().isoformat(),
                             "sent": sent_at.isoformat() if sent_at else None},
                    run_after=now_utc() + DICTATE_POLL,
                )
            return
    except sarvam.SpeechUnavailable:
        await say(user, "voice.type_please" if duration <= CLIP_MAX_SECONDS else "voice.too_long_now")
        return
    await on_transcript(user, transcript, event, sent_at=sent_at)


async def on_transcript(
    user: User, transcript: sarvam.Transcript, event: Event, sent_at: datetime | None = None
) -> None:
    if not transcript.text.strip():
        await say(user, "voice.empty")
        return
    if transcript.lang and transcript.lang in i18n.LANGUAGES and transcript.lang != user.lang:
        async with db.session() as s, s.begin():
            await s.execute(update(User).where(User.id == user.id).values(lang=transcript.lang))
        user.lang = transcript.lang
    await on_text(user, transcript.text, event, sent_at=sent_at)


async def handle_dictate_job(event: Event) -> None:
    p = event.payload
    user = await load_user(event.user_id)
    # Kept until the text is handled, so a retry after a planner or Telegram failure can read it again.
    transcript = await sarvam.poll_dictate_job(p["job_id"], delete=False)
    if transcript is not None:
        sent = datetime.fromisoformat(p["sent"]) if p.get("sent") else None
        await on_transcript(user, transcript, event, sent_at=sent)
        await sarvam.delete_dictate_job(p["job_id"])
        return
    if now_utc() - datetime.fromisoformat(p["started"]) > DICTATE_JOB_MAX_WAIT:
        await say(user, "voice.too_long_now")
        return
    n = p["n"] + 1
    async with db.session() as s, s.begin():
        await worker.enqueue(
            s, source_id=f"dictjob:{p['job_id']}:{n}", kind="dictate_job", user_id=user.id,
            payload={**p, "n": n}, run_after=now_utc() + DICTATE_POLL,
        )


# --- commands ------------------------------------------------------------------------------------

_TIME = re.compile(r"^([01]?\d|2[0-3])[:.]([0-5]\d)$")


async def on_command(user: User, text: str, event: Event) -> None:
    cmd, _, arg = text.partition(" ")
    cmd = cmd.split("@")[0].lower()
    arg = arg.strip()
    if cmd == "/start":
        await say(user, "welcome")
        if not user.area:
            await say(user, "ask_area")
    elif cmd == "/plan":
        # /plan runs Bulbul (and twice after 18:00), so it counts as a message.
        if _first_attempt(event) and await over_limit(user, "message", 1, get_settings().limit_messages):
            await say(user, "limit.messages")
            return
        now = now_ist()
        await plan.send_day_plan(user, now.date(), mark_sent=False)
        if now.hour >= 18:
            await plan.send_day_plan(user, now.date() + timedelta(days=1), mark_sent=False)
    elif cmd == "/plan_time":
        m = _TIME.match(arg)
        if not m:
            await say(user, "plan_time.usage")
            return
        hhmm = f"{int(m[1]):02d}:{m[2]}"
        async with db.session() as s, s.begin():
            await s.execute(
                update(User).where(User.id == user.id)
                .values(plan_time=datetime.strptime(hhmm, "%H:%M").time(), plan_enabled=True)
            )
        await say(user, "plan_time.set", time=hhmm)
    elif cmd == "/plan_off":
        async with db.session() as s, s.begin():
            await s.execute(update(User).where(User.id == user.id).values(plan_enabled=False))
        await say(user, "plan_time.off")
    elif cmd == "/language":
        codes = list(i18n.LANGUAGES.items())
        rows = [[(name, f"lg:{code}") for code, name in codes[i:i + 3]] for i in range(0, len(codes), 3)]
        await say(user, "language.pick", rows)
    elif cmd == "/forget":
        await say(user, "forget.confirm", [[("✅", "fg:y"), ("✖", "fg:n")]])
    else:
        await say(user, "help")


# --- button taps ---------------------------------------------------------------------------------


async def on_callback(user: User, cq: dict, event: Event) -> None:
    try:
        # Only stops the button's spinner. A tap queued behind a long planner turn, or a retry, gets
        # "query is too old"; that must not lose the tap itself.
        await telegram.answer_callback(cq["id"])
    except telegram.TelegramError:
        log.info("answerCallbackQuery failed (late or repeated)")
    data: str = cq.get("data") or ""
    msg = cq.get("message") or {}
    chat_id, message_id = msg.get("chat", {}).get("id", user.tg_chat_id), msg.get("message_id", 0)
    kind, *parts = data.split(":")
    try:
        if kind == "bk" and len(parts) == 2:
            await bookings.on_booking_tap(user, int(parts[0]), parts[1] == "y", chat_id, message_id)
        elif kind == "of" and len(parts) == 2:
            await bookings.on_offer_tap(user, int(parts[0]), parts[1] == "y", chat_id, message_id)
        elif kind == "cq" and len(parts) == 3:
            await agent.answer_choice(user, int(parts[0]), int(parts[1]), int(parts[2]), event.id)
        elif kind == "ph" and len(parts) == 2:
            await photos.on_draft_tap(user, int(parts[0]), parts[1] == "y", chat_id, message_id)
        elif kind == "alt" and len(parts) == 1:
            # Each tap starts a planner turn, and the button stays, so taps count as messages.
            if _first_attempt(event) and await over_limit(
                user, "message", 1, get_settings().limit_messages
            ):
                await say(user, "limit.messages")
                return
            await bookings.on_alternative_tap(user, int(parts[0]), event.id)
        elif kind == "lg" and len(parts) == 1 and parts[0] in i18n.LANGUAGES:
            script = "Latn" if parts[0] == "en-IN" else "native"
            async with db.session() as s, s.begin():
                await s.execute(update(User).where(User.id == user.id).values(lang=parts[0], script=script))
            user.lang, user.script = parts[0], script
            await say(user, "language.set")
        elif kind == "fg" and parts == ["y"]:
            await forget(user)
        elif kind == "fg":
            await say(user, "forget.kept")
        else:
            log.warning("unknown callback data")
    except ValueError:
        log.warning("bad callback data")


async def forget(user: User) -> None:
    """docs/design.md §6.14."""
    async with db.session() as s:
        calling = (
            await s.execute(select(Booking.id).where(Booking.user_id == user.id, Booking.state == "calling"))
        ).first()
        sessions = (
            await s.execute(select(PlannerSession.sarvam_session_id).where(PlannerSession.user_id == user.id))
        ).scalars().all()
    if calling:
        await say(user, "forget.busy")
        return
    done_text = await i18n.t("forget.done", user.lang, user.script)
    for sid in sessions:
        await agent.delete_remote_session(sid)
    async with db.session() as s, s.begin():
        await s.execute(delete(User).where(User.id == user.id))
    await telegram.send_message(user.tg_chat_id, done_text)


# --- morning plan --------------------------------------------------------------------------------


async def handle_morning_plan(event: Event) -> None:
    user = await load_user(event.user_id)
    day = datetime.fromisoformat(event.payload["date"]).date()
    if user.last_plan_date == day:
        return
    try:
        await plan.send_day_plan(user, day, mark_sent=True)
    except telegram.TelegramBlocked:
        # The user blocked the bot: stop morning plans rather than retrying every day.
        async with db.session() as s, s.begin():
            await s.execute(update(User).where(User.id == user.id).values(plan_enabled=False))
        log.info("user %s blocked the bot; morning plan turned off", user.id)
