"""Telegram module against httpx.MockTransport: no real Bot API call."""

import json

import httpx
import pytest

from app import telegram
from app.config import get_settings

TOKEN = "123:SECRET-TOKEN"


@pytest.fixture
def api(monkeypatch):
    """Install a fake Bot API; `calls` records (method, body) and `replies` maps method -> list of bodies."""
    monkeypatch.setattr(get_settings(), "telegram_bot_token", TOKEN)
    calls: list[tuple[str, object]] = []
    replies: dict[str, list[dict]] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.startswith(f"/file/bot{TOKEN}/"):
            return httpx.Response(200, content=b"OGGDATA")
        method = path.rsplit("/", 1)[1]
        is_json = req.headers["content-type"].startswith("application/json")
        calls.append((method, json.loads(req.content) if is_json else req.content))
        queue = replies.get(method)
        body = queue.pop(0) if queue else {"ok": True, "result": {"message_id": len(calls)}}
        return httpx.Response(200, json=body)

    monkeypatch.setattr(telegram, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(telegram.asyncio, "sleep", _no_sleep)
    return calls, replies


async def _no_sleep(_):
    pass


async def test_send_message_plain_with_buttons(api):
    calls, _ = api
    mid = await telegram.send_message(5, "hi *there*", [[("Book", "bk:1:y"), ("No", "bk:1:n")]])
    assert mid == 1
    method, body = calls[0]
    assert method == "sendMessage" and "parse_mode" not in body
    assert body["reply_markup"] == {
        "inline_keyboard": [
            [{"text": "Book", "callback_data": "bk:1:y"}, {"text": "No", "callback_data": "bk:1:n"}]
        ]
    }


async def test_long_message_split_buttons_on_last(api):
    calls, _ = api
    mid = await telegram.send_message(5, "a" * 5000, [[("x", "y")]])
    assert [len(b["text"]) for _, b in calls] == [4096, 904]
    assert "reply_markup" not in calls[0][1] and "reply_markup" in calls[1][1]
    assert mid == 2


async def test_429_retried_once(api):
    calls, replies = api
    replies["sendMessage"] = [
        {"ok": False, "error_code": 429, "description": "Too Many", "parameters": {"retry_after": 1}}
    ]
    assert await telegram.send_message(5, "hi") == 2
    assert len(calls) == 2


async def test_error_hides_token(api):
    _, replies = api
    replies["sendMessage"] = [{"ok": False, "error_code": 400, "description": f"bad bot{TOKEN}"}]
    with pytest.raises(telegram.TelegramError) as e:
        await telegram.send_message(5, "hi")
    assert TOKEN not in str(e.value) and e.value.error_code == 400


async def test_edit_not_modified_ignored(api):
    _, replies = api
    replies["editMessageText"] = [
        {"ok": False, "error_code": 400, "description": "Bad Request: message is not modified: same"}
    ]
    await telegram.edit_message(5, 9, "same")


async def test_send_voice_multipart(api):
    calls, _ = api
    assert await telegram.send_voice(5, b"OGG", caption="plan") == 1
    method, raw = calls[0]
    assert method == "sendVoice" and b'filename="plan.ogg"' in raw and b"audio/ogg" in raw


async def test_download_file(api):
    calls, replies = api
    replies["getFile"] = [{"ok": True, "result": {"file_path": "voice/a.oga", "file_size": 7}}]
    assert await telegram.download_file("F1") == b"OGGDATA"
    replies["getFile"] = [{"ok": True, "result": {"file_path": "voice/b.oga", "file_size": 21 * 1024 * 1024}}]
    with pytest.raises(telegram.TelegramError):
        await telegram.download_file("F2")


async def test_set_webhook(api):
    calls, _ = api
    await telegram.set_webhook("https://x/telegram", "s3cret")
    assert calls[0] == (
        "setWebhook",
        {
            "url": "https://x/telegram",
            "secret_token": "s3cret",
            "allowed_updates": ["message", "callback_query"],
            "drop_pending_updates": False,
        },
    )
