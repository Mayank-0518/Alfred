"""Dub a forwarded video or audio clip into the user's language with Sarvam Content Studio's Dubbing API.

A reel about a restaurant in Tamil, a friend's voice clip in Bengali: the user sends it, and Alfred sends it
back dubbed into their language, in the same speaker's cloned voice.
The clip is only in memory while it uploads.
Billed per second of source media (₹40 a minute), so clips are capped at DUB_MAX_SECONDS and a few a day.
"""

import logging
from datetime import datetime, timedelta

import httpx
import pydantic

from app import db, i18n, sarvam, telegram, worker
from app.config import get_settings
from app.db import Event, User
from app.errors import PermanentError
from app.ist import now_utc, today_ist
from app.photos import _load_user, _sarvam_errors, _say

log = logging.getLogger("dub")

DUB_MAX_SECONDS = 60
TELEGRAM_MAX_BYTES = 20 * 1024 * 1024  # getFile refuses bigger files
POLL = timedelta(seconds=10)
MAX_WAIT = timedelta(minutes=10)
# Dubbing targets: English, the 11 core languages and Assamese. Odia is or-IN on Dubbing, od-IN elsewhere.
TARGETS = {"en-IN", "hi-IN", "bn-IN", "gu-IN", "kn-IN", "ml-IN", "mr-IN", "or-IN", "pa-IN", "ta-IN", "te-IN",
           "as-IN"}


def target_for(lang: str) -> str | None:
    code = "or-IN" if lang == "od-IN" else lang
    return code if code in TARGETS else None


async def start(
    user: User, media: dict, is_video: bool, event: Event, count: bool = True, clip: bytes | None = None
) -> None:
    """Check the clip, create the dubbing job, upload it, start it, and queue a `dub_job` poll."""
    target = target_for(user.lang)
    if target is None:
        await _say(user, "dub.unsupported")
        return
    duration = int(media.get("duration") or 0)
    if duration > DUB_MAX_SECONDS or (media.get("file_size") or 0) > TELEGRAM_MAX_BYTES:
        await _say(user, "dub.too_long", max=DUB_MAX_SECONDS)
        return
    if count:
        async with db.session() as s, s.begin():
            used = await db.bump_usage(s, user.id, today_ist(), "dub")
        if used > get_settings().limit_dubs:
            await _say(user, "limit.dubs")
            return
        await _say(user, "dub.working")
    if clip is None:
        clip = await telegram.download_file(media["file_id"])
    try:
        async with _sarvam_errors():
            job = await sarvam.client().dubbing.create(
                source_language_code="auto", target_language_codes=[target],
                export_options=["video" if is_video else "audio"],
                voice_cloning=True, job_name=f"alfred-{event.id}",
            )
            # The format is read from the bytes, so the type only has to be plausible.
            mime = media.get("mime_type") or ("video/mp4" if is_video else "audio/mpeg")
            await sarvam.client().dubbing.upload(job.data.upload_url, clip, content_type=mime)
            try:
                await sarvam.client().dubbing.start(job_id=job.data.job_id)
            except pydantic.ValidationError:
                # sarvamai 0.1.52 expects `job_id` in the 2xx reply, but the API sends `project_id`: the job
                # did start, only the parse failed.
                pass
    except PermanentError:
        raise
    except Exception as err:
        # Each create is billed once started; a retry could start a second paid job, so never retry.
        raise PermanentError("dubbing job could not start", "dub.failed") from err
    async with db.session() as s, s.begin():
        await worker.enqueue(
            s, source_id=f"dub:{job.data.job_id}:1", kind="dub_job", user_id=user.id,
            run_after=now_utc() + POLL,
            payload={"job_id": job.data.job_id, "user_id": user.id, "n": 1, "video": is_video,
                     "started": now_utc().isoformat()},
        )


async def handle_dub_job(event: Event) -> None:
    p = event.payload
    user = await _load_user(p["user_id"])
    async with _sarvam_errors():
        live = (await sarvam.client().dubbing.get_live_status(job_id=p["job_id"])).data
    if live.status in ("failed", "partial_failure", "deleted"):
        raise PermanentError(f"dub job {live.status}: {live.error_message}", "dub.failed")
    url = None
    if live.status == "completed":
        async with _sarvam_errors():
            exports = (await sarvam.client().dubbing.get_export_status(job_id=p["job_id"])).data.exports
        # The export list stays empty for ~40 s after `completed`; use only an export that is completed.
        url = next((e.download_url for e in exports if e.status == "completed" and e.download_url), None)
        if url is None and any(e.status == "failed" for e in exports):
            raise PermanentError("dub export failed", "dub.failed")
    if url is None:
        if now_utc() - datetime.fromisoformat(p["started"]) >= MAX_WAIT:
            raise PermanentError("dub job timed out", "dub.failed")
        n = p["n"] + 1
        async with db.session() as s, s.begin():
            await worker.enqueue(s, source_id=f"dub:{p['job_id']}:{n}", kind="dub_job", user_id=user.id,
                                 payload={**p, "n": n}, run_after=now_utc() + POLL)
        return
    async with httpx.AsyncClient(timeout=60) as http:
        r = await http.get(url)  # signed and short-lived: never logged
        r.raise_for_status()
    caption = await i18n.t("dub.done", user.lang, user.script)
    field, name, mime = \
        ("video", "dub.mp4", "video/mp4") if p["video"] else ("audio", "dub.wav", "audio/wav")
    await telegram.call(f"send{field.title()}", chat_id=user.tg_chat_id, caption=caption,
                        files={field: (name, r.content, mime)})
