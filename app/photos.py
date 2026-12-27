"""Photo to plan item with Document AI and Sarvam 105B (Photos package; docs/design.md §6.13).

The photo bytes live only in memory for the extract request; nothing is written to disk or the database.
"""

import json
import logging
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta

from pydantic import BaseModel, Field, ValidationError
from sarvamai import AsyncSarvamAI
from sarvamai.core.api_error import ApiError
from sqlalchemy import delete, update

from app import db, i18n, telegram, worker
from app.config import get_settings
from app.db import Event, PlanItem, User
from app.errors import PermanentError
from app.ist import IST, now_utc, today_ist

log = logging.getLogger("photos")

POLL = timedelta(seconds=5)
MAX_WAIT = timedelta(seconds=90)
MIN_CONFIDENCE = 0.6
TERMINAL = {"completed", "partially_completed", "failed", "rejected"}

# research/models-prism-docai-platform.md §3, "Concrete request: photo → plan item".
EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "is_event_document": {
            "type": "boolean",
            "description": "True if this is an invitation, ticket, booking or appointment slip",
        },
        "document_kind": {
            "type": "string",
            "enum": ["invitation", "ticket", "appointment", "booking", "other"],
            "description": "Kind of document",
        },
        "title": {"type": "string", "description": "Name of the event or appointment, e.g. wedding reception "
                                                   "of X and Y, movie name, doctor visit"},
        "date": {"type": "string", "description": "Event date as printed on the document"},
        "start_time": {"type": "string", "description": "Start or reporting time as printed"},
        "end_time": {"type": "string", "description": "End time as printed, if any"},
        "venue_name": {"type": "string",
                       "description": "Name of the venue, hall, cinema, clinic or hospital"},
        "venue_address": {"type": "string", "description": "Address of the venue as printed"},
        "host_or_provider": {"type": "string", "description": "Host family, doctor or company issuing it"},
        "reference": {"type": "string", "description": "Booking, ticket, token or seat number"},
    },
}
EXTRACT_INSTRUCTIONS = (
    "Read printed and handwritten text in any Indian language or English. Keep dates and times exactly as "
    "printed. If an invitation lists several functions, put the main one in title/date/start_time and leave "
    "the rest out."
)

DRAFT_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "date": {"type": "string", "description": "YYYY-MM-DD"},
        "start": {"type": "string", "description": "HH:MM, 24-hour"},
        "end": {"type": ["string", "null"], "description": "HH:MM, 24-hour, or null"},
        "place_name": {"type": ["string", "null"]},
    },
    "required": ["title", "date", "start", "end", "place_name"],
    "additionalProperties": False,
}
DRAFT_PROMPT = (
    "You turn fields read from a photo of an invitation, ticket or appointment slip into one plan item. "
    "Today in India is {today}. Resolve the printed date to YYYY-MM-DD (a date without a year is the next "
    "one on or after today) and the printed times to 24-hour HH:MM. Write the title briefly in the language "
    "with code {lang}. Use the venue name as place_name, or null. Reply with JSON only."
)


class Draft(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    date: date
    start: time
    end: time | None = None
    place_name: str | None = Field(default=None, max_length=200)


_client: AsyncSarvamAI | None = None


def client() -> AsyncSarvamAI:
    global _client
    if _client is None:
        _client = AsyncSarvamAI(api_subscription_key=get_settings().sarvam_api_key)
    return _client


@asynccontextmanager
async def _sarvam_errors():
    """402 pauses the service; other 4xx (except retryable ones) won't get better on retry."""
    try:
        yield
    except ApiError as err:
        code = err.status_code or 0
        if code == 402:
            raise PermanentError("sarvam 402", "service.paused") from err
        if 400 <= code < 500 and code not in (408, 409, 429):
            raise PermanentError(f"sarvam {code}") from err
        raise


async def _say(user: User, key: str, buttons: telegram.Buttons | None = None, **values: object) -> int:
    text = await i18n.t(key, user.lang, user.script, **values)
    return await telegram.send_message(user.tg_chat_id, text, buttons)


async def start(
    user: User, file_id: str, file_unique_id: str, event: Event, count: bool = True, caption: str = ""
) -> None:
    """Download the photo, start a Document AI extract job and queue a `doc_job` poll.
    count=False on a retry of the same event: the photo was already counted and "Reading…" already sent."""
    if count:
        async with db.session() as s, s.begin():
            used = await db.bump_usage(s, user.id, today_ist(), "photo")
        if used > get_settings().limit_photos:
            await _say(user, "limit.photos")
            return
        await _say(user, "photo.reading")
    image = await telegram.download_file(file_id)
    from app import food  # noqa: PLC0415 - food imports photos

    if await food.on_photo(user, image, caption, event):
        return
    async with _sarvam_errors():
        job = await client().doc_ai.extract(
            file=[("photo.jpg", image, "image/jpeg")],
            schema=json.dumps(EXTRACT_SCHEMA),
            instructions=EXTRACT_INSTRUCTIONS,
            mode="basic",
            # Default OCR language is `indic`; the research advises en-IN only for English documents.
            # shortcut: guesses the document language from the user's, test on real mixed cards.
            **({"language": "en-IN"} if user.lang == "en-IN" else {}),
            # Per event, not per file: the same photo sent again must start a new job (the old job's poll
            # event already exists), while a retry of this event gets the same job back.
            idempotency_key=f"tg-{file_unique_id}-{event.id}",
        )
    del image
    async with db.session() as s, s.begin():
        await worker.enqueue(
            s, source_id=f"doc:{job.job_id}:1", kind="doc_job", user_id=user.id, run_after=now_utc() + POLL,
            payload={"job_id": job.job_id, "user_id": user.id, "n": 1,
                     "started": now_utc().isoformat(), "date": today_ist().isoformat()},
        )


def confident_fields(result: dict, annotations: dict) -> dict:
    """Fields at or above MIN_CONFIDENCE; a date's ISO `normalized_value` replaces the printed one."""
    out = {}
    for name, value in result.items():
        note = annotations.get(name) or {}
        if value in (None, "") or (note.get("confidence") or 0) < MIN_CONFIDENCE:
            continue
        out[name] = value
        if note.get("normalized_value"):
            out[f"{name}_normalized"] = note["normalized_value"]
    return out


async def handle_doc_job(event: Event) -> None:
    p = event.payload
    user = await _load_user(p["user_id"])
    async with _sarvam_errors():
        status = (await client().doc_ai.get_status(job_id=p["job_id"])).status
    if status not in TERMINAL:
        if now_utc() - datetime.fromisoformat(p["started"]) >= MAX_WAIT:
            raise PermanentError("doc job timed out")
        n = p["n"] + 1
        async with db.session() as s, s.begin():
            await worker.enqueue(s, source_id=f"doc:{p['job_id']}:{n}", kind="doc_job", user_id=user.id,
                                 payload={**p, "n": n}, run_after=now_utc() + POLL)
        return
    if status == "failed":
        raise PermanentError("doc job failed")
    fields = {}
    if status != "rejected":
        async with _sarvam_errors():
            res = await client().doc_ai.get_results(p["job_id"])
        fields = confident_fields(res.result or {}, res.annotations or {})
    if not fields.get("is_event_document") or "date" not in fields:
        await _say(user, "photo.no_event")
        return

    draft = await _to_draft(fields, date.fromisoformat(p["date"]), user.lang)
    if draft is None:
        await _say(user, "photo.no_event")
        return
    async with db.session() as s, s.begin():
        item = PlanItem(
            user_id=user.id, title=draft.title, place_name=draft.place_name, status="draft", source="photo",
            starts_at=datetime.combine(draft.date, draft.start, IST),
            ends_at=datetime.combine(draft.date, draft.end, IST) if draft.end else None,
        )
        s.add(item)
        await s.flush()
        item_id = item.id
    add = await i18n.t("photo.add", user.lang, user.script)
    discard = await i18n.t("photo.discard", user.lang, user.script)
    await _say(user, "photo.draft", [[(add, f"ph:{item_id}:y"), (discard, f"ph:{item_id}:n")]],
               title=draft.title, date=i18n.fmt_date(draft.date, user.lang),
               time=i18n.fmt_time(draft.start, user.lang))


async def _to_draft(fields: dict, today: date, lang: str) -> Draft | None:
    async with _sarvam_errors():
        resp = await client().chat.completions_v2(
            model="sarvam-105b",
            reasoning_effort="low",
            max_tokens=800,
            messages=[
                {"role": "system", "content": DRAFT_PROMPT.format(today=today.isoformat(), lang=lang)},
                {"role": "user", "content": json.dumps(fields, ensure_ascii=False)},
            ],
            response_format={"type": "json_schema",
                             "json_schema": {"name": "plan_item", "strict": True, "schema": DRAFT_SCHEMA}},
        )
    try:
        return Draft.model_validate_json(resp.choices[0].message.content or "")
    except ValidationError:
        log.warning("photo draft did not validate")
        return None


async def _load_user(user_id: int) -> User:
    async with db.session() as s:
        user = await s.get(User, user_id)
    if user is None:
        raise PermanentError("user deleted")
    return user


async def on_draft_tap(user: User, item_id: int, accept: bool, chat_id: int, message_id: int) -> None:
    """`ph:<id>:y|n`."""
    mine = (PlanItem.id == item_id, PlanItem.user_id == user.id, PlanItem.status == "draft")
    async with db.session() as s, s.begin():
        if accept:
            hit = (await s.execute(update(PlanItem).where(*mine).values(status="planned")
                                   .returning(PlanItem.id))).scalar_one_or_none()
        else:
            hit = (await s.execute(delete(PlanItem).where(*mine).returning(PlanItem.id))).scalar_one_or_none()
    if hit is None:  # someone else's, or already handled by an earlier tap
        return
    key = "photo.added" if accept else "photo.discarded"
    await telegram.edit_message(chat_id, message_id, await i18n.t(key, user.lang, user.script))
