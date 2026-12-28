"""FastAPI app: three routes that only save events, plus the background dispatcher and clock.

Routes never call outside APIs, so Telegram and Sarvam always get a fast 200 (docs/design.md §5, §6.8).
"""

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from app import db, handlers, worker
from app.config import get_settings
from app.db import Booking, User
from app.ist import today_ist

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    handlers.register()
    stop = asyncio.Event()
    tasks = await worker.start_background(stop)
    yield
    stop.set()
    await asyncio.wait(tasks, timeout=35)
    await db.engine().dispose()


app = FastAPI(title="alfred", lifespan=lifespan, docs_url=None, redoc_url=None)


LANDING = Path(__file__).resolve().parent.parent / "site" / "index.html"


@app.get("/", include_in_schema=False)
async def landing() -> FileResponse:
    return FileResponse(LANDING, media_type="text/html")


@app.get("/healthz")
async def healthz() -> dict:
    async with db.session() as s:
        await s.execute(text("SELECT 1"))
    return {"ok": True}


def _sender(update: dict) -> tuple[dict, dict] | None:
    """(from, chat) for private-chat messages and button taps; None for anything we ignore."""
    if cq := update.get("callback_query"):
        frm, chat = cq.get("from"), (cq.get("message") or {}).get("chat")
    elif msg := update.get("message"):
        frm, chat = msg.get("from"), msg.get("chat")
    else:
        return None
    if not frm or not chat or chat.get("type") != "private" or frm.get("is_bot"):
        return None
    return frm, chat


@app.post("/telegram")
async def telegram_webhook(request: Request) -> dict:
    secret = get_settings().telegram_webhook_secret
    got = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secret or not hmac.compare_digest(got, secret):
        raise HTTPException(status_code=401)
    update = await request.json()
    who = _sender(update)
    if who is None or "update_id" not in update:
        return {}
    frm, chat = who
    async with db.session() as s, s.begin():
        user_id = (
            await s.execute(
                insert(User)
                # last_plan_date=today: a new user's first morning plan is tomorrow's, not one minute
                # after /start (on conflict this column is left alone).
                .values(tg_user_id=frm["id"], tg_chat_id=chat["id"], first_name=frm.get("first_name"),
                        last_plan_date=today_ist())
                .on_conflict_do_update(
                    index_elements=["tg_user_id"],
                    set_={"tg_chat_id": chat["id"], "first_name": frm.get("first_name")},
                )
                .returning(User.id)
            )
        ).scalar_one()
        await worker.enqueue(
            s, source_id=f"tg:{update['update_id']}", kind="tg_update", user_id=user_id, payload=update
        )
    return {}


@app.post("/calls/{token}")
async def call_finished(token: str, request: Request) -> dict:
    """Voice Agents call-end webhook. It is unsigned, so the secret token and attempt_id stand in."""
    async with db.session() as s, s.begin():
        booking = (await s.execute(select(Booking).where(Booking.call_token == token))).scalar_one_or_none()
        if booking is None:
            raise HTTPException(status_code=404)
        if booking.state != "calling":
            return {}  # a repeat after the result was handled
        body = await request.json()
        attempt_id = body.get("attempt_id")
        # attempt_id may still be unsaved: a call that fails at once can report before place_call commits
        # it. The token proves the sender; the call_result handler adopts the body's attempt_id then.
        if not attempt_id or (booking.attempt_id and attempt_id != booking.attempt_id):
            raise HTTPException(status_code=400)
        await worker.enqueue(
            s, source_id=f"call:{attempt_id}", kind="call_result", user_id=booking.user_id,
            payload={"booking_id": booking.id, "body": body},
        )
    return {}
