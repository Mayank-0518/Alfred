"""Telegram Bot API calls through httpx (Telegram package; docs/design.md §5)."""

import asyncio
import logging

import httpx

from app.config import get_settings
from app.errors import PermanentError

Buttons = list[list[tuple[str, str]]]  # rows of (label, callback_data)

API = "https://api.telegram.org"
MAX_TEXT = 4096
MAX_DOWNLOAD = 20 * 1024 * 1024  # the Bot API refuses getFile above 20 MB anyway

# httpx logs every request URL at INFO, and our URLs contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)

_client: httpx.AsyncClient | None = None


class TelegramError(Exception):
    """Telegram answered ok:false. The message never contains the bot token."""

    def __init__(self, method: str, error_code: int | None, description: str):
        super().__init__(f"{method}: {error_code} {description}")
        self.error_code = error_code
        self.description = description


class TelegramBlocked(TelegramError, PermanentError):
    """403: the user blocked the bot (or deleted their account); retrying can't help."""

    user_message = "error.generic"


def _token() -> str:
    return get_settings().telegram_bot_token


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=15)
    return _client


async def call(method: str, *, files: dict | None = None, **params: object) -> object:
    """Call a Bot API method and return its `result`. Retries once on a 429 after `retry_after`."""
    params = {k: v for k, v in params.items() if v is not None}
    url = f"{API}/bot{_token()}/{method}"
    for attempt in (1, 2):
        try:
            if files:
                resp = await client().post(url, data={k: str(v) for k, v in params.items()}, files=files)
            else:
                resp = await client().post(url, json=params)
            body = resp.json()
        except (httpx.HTTPError, ValueError) as err:
            # httpx errors can carry the request URL; re-raise without it.
            raise TelegramError(method, None, type(err).__name__) from None
        if body.get("ok"):
            return body.get("result")
        retry_after = (body.get("parameters") or {}).get("retry_after")
        if body.get("error_code") == 429 and retry_after and attempt == 1:
            await asyncio.sleep(retry_after)
            continue
        error = TelegramBlocked if body.get("error_code") == 403 else TelegramError
        raise error(method, body.get("error_code"), str(body.get("description", "")).replace(_token(), "***"))
    raise AssertionError("unreachable")


def _markup(buttons: Buttons | None) -> dict | None:
    if not buttons:
        return None
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}


def _chunks(text: str) -> list[str]:
    # shortcut: splits at exactly 4096 chars, even mid-word; split on newlines if long plans read badly.
    return [text[i : i + MAX_TEXT] for i in range(0, len(text), MAX_TEXT)] or [""]


async def send_message(chat_id: int, text: str, buttons: Buttons | None = None) -> int:
    """Send a message, optionally with an inline keyboard. Returns the message ID."""
    # No parse_mode: user and model text is sent as plain text so it can never break formatting.
    parts = _chunks(text)
    result: dict = {}
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        result = await call(
            "sendMessage", chat_id=chat_id, text=part, reply_markup=_markup(buttons) if last else None
        )
    return result["message_id"]


async def edit_message(chat_id: int, message_id: int, text: str, buttons: Buttons | None = None) -> None:
    try:
        await call(
            "editMessageText",
            chat_id=chat_id,
            message_id=message_id,
            text=text[:MAX_TEXT],
            reply_markup=_markup(buttons),
        )
    except TelegramError as err:
        if "message is not modified" not in err.description:
            raise


async def answer_callback(callback_query_id: str, text: str | None = None) -> None:
    await call("answerCallbackQuery", callback_query_id=callback_query_id, text=text)


async def send_chat_action(chat_id: int, action: str) -> None:
    """`typing` or `record_voice`."""
    await call("sendChatAction", chat_id=chat_id, action=action)


async def send_voice(chat_id: int, ogg: bytes, caption: str | None = None) -> int:
    """Send Ogg/Opus bytes as a voice note. Returns the message ID."""
    result = await call(
        "sendVoice", chat_id=chat_id, caption=caption, files={"voice": ("plan.ogg", ogg, "audio/ogg")}
    )
    return result["message_id"]


async def download_file(file_id: str) -> bytes:
    """getFile, then download the bytes into memory. Never written to disk."""
    info = await call("getFile", file_id=file_id)
    if (info.get("file_size") or 0) > MAX_DOWNLOAD or not info.get("file_path"):
        raise TelegramError("getFile", None, "file too big or unavailable")
    try:
        resp = await client().get(f"{API}/file/bot{_token()}/{info['file_path']}")
    except httpx.HTTPError as err:
        raise TelegramError("download", None, type(err).__name__) from None
    if resp.status_code != 200:
        raise TelegramError("download", resp.status_code, "download failed")
    if len(resp.content) > MAX_DOWNLOAD:
        raise TelegramError("download", None, "file too big")
    return resp.content


async def set_webhook(url: str, secret: str) -> None:
    await call(
        "setWebhook",
        url=url,
        secret_token=secret,
        allowed_updates=["message", "callback_query"],
        drop_pending_updates=False,
    )
