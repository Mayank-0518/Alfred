"""Point Telegram at this deployment: `uv run python -m scripts.set_webhook`.

Needs PUBLIC_URL, TELEGRAM_BOT_TOKEN and TELEGRAM_WEBHOOK_SECRET in the environment or .env.
"""

import asyncio
import json

from app import telegram
from app.config import get_settings

COMMANDS = [
    ("start", "Start and set your home area"),
    ("plan", "Today's plan"),
    ("plan_time", "Morning plan time, e.g. /plan_time 07:30"),
    ("plan_off", "Stop the morning plan"),
    ("language", "Choose your language"),
    ("forget", "Delete everything about me"),
    ("help", "What I can do"),
]


async def main() -> None:
    s = get_settings()
    if not (s.telegram_bot_token and s.telegram_webhook_secret and s.public_url.startswith("https://")):
        raise SystemExit("Set TELEGRAM_BOT_TOKEN, TELEGRAM_WEBHOOK_SECRET and an https PUBLIC_URL first.")
    await telegram.set_webhook(s.public_url.rstrip("/") + "/telegram", s.telegram_webhook_secret)
    await telegram.call("setMyCommands", commands=[{"command": c, "description": d} for c, d in COMMANDS])
    print(json.dumps(await telegram.call("getWebhookInfo"), indent=2))


if __name__ == "__main__":
    asyncio.run(main())
