"""Food in a reel or photo: Gemma 4 on Sarvam Token Factory names the dish, the planner finds where to eat it.

Nothing is written to disk: the video sits in an anonymous in-memory file (memfd) only while ffmpeg reads
frames from it, and frames come back through a pipe. Gemma reads images, not video, so we send a few frames.
"""

import asyncio
import base64
import json
import logging
import os

from pydantic import BaseModel, ValidationError

from app import agent, dub, sarvam, telegram
from app.db import Event, User
from app.photos import _sarvam_errors

log = logging.getLogger("food")

FRAMES = 6
FRAME_WIDTH = 512
JPEG_START = b"\xff\xd8\xff"
LOOK_SCHEMA = {
    "type": "object",
    "properties": {
        "is_food": {"type": "boolean", "description": "A dish or drink is clearly the subject"},
        "dish": {"type": "string", "description": "Most likely dish, e.g. Hyderabadi chicken biryani"},
        "cuisine": {"type": "string", "description": "e.g. Hyderabadi, Chinese, South Indian, cafe"},
        "description": {"type": "string", "description": "One or two sentences: what it is and looks like"},
    },
    "required": ["is_food", "dish", "cuisine", "description"],
    "additionalProperties": False,
}
LOOK_PROMPT = (
    "These are frames from a short video or a photo a user in India sent. Say whether food or drink is "
    "clearly the subject. If it is, name the most likely dish as people in India would order it, its "
    "cuisine, and describe it in one or two sentences. Use on-screen text such as a dish or restaurant name "
    "if you can read it. Reply with JSON only."
)


class Look(BaseModel):
    is_food: bool
    dish: str = ""
    cuisine: str = ""
    description: str = ""


async def frames(video: bytes, duration: int) -> list[bytes]:
    """FRAMES evenly spaced JPEG frames, scaled down, read from memory; [] if ffmpeg can't read it."""
    fd = os.memfd_create("clip")  # RAM only: no path on any filesystem
    try:
        os.write(fd, video)
        rate = FRAMES / max(duration, 1)
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-v", "error", "-i", f"/proc/self/fd/{fd}",
            "-vf", f"fps={rate:.4f},scale={FRAME_WIDTH}:-2", "-frames:v", str(FRAMES),
            "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "5", "-",
            pass_fds=(fd,), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    finally:
        os.close(fd)
    if proc.returncode != 0:
        return []
    return [JPEG_START + part for part in out.split(JPEG_START) if part]


async def look(images: list[bytes]) -> Look | None:
    """Gemma 4 (Token Factory) looks at the images; None if the answer doesn't parse."""
    content: list[dict] = [{"type": "text", "text": LOOK_PROMPT}] + [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(i).decode()}}
        for i in images
    ]
    async with _sarvam_errors():
        resp = await sarvam.client().chat.completions_v2(
            model="gemma4",
            max_tokens=400,
            messages=[{"role": "user", "content": content}],
            response_format={"type": "json_schema",
                             "json_schema": {"name": "food", "strict": True, "schema": LOOK_SCHEMA}},
        )
    try:
        return Look.model_validate_json(resp.choices[0].message.content or "")
    except ValidationError:
        log.warning("food look did not validate")
        return None


async def find_it(user: User, seen: Look, caption: str, event: Event) -> None:
    """Hand the dish to the planner as the user's request, so search, choice and booking work as usual."""
    request = (
        f"I sent a photo or reel of food. It looks like {seen.dish} ({seen.cuisine}): {seen.description} "
        "Tell me briefly what the dish is, then find the nearest places that serve it: search with"
        " the dish's key word (for example biryani, momos, dosa)"
        " and leave out places that clearly don't serve it."
    )
    if caption:
        request += f" My caption: {json.dumps(caption, ensure_ascii=False)}"
    await agent.handle_user_text(user, request, event.id)


async def on_photo(user: User, image: bytes, caption: str, event: Event) -> bool:
    """True if the photo was food and went to the planner; False means use the Document AI flow."""
    seen = await look([image])
    if seen is None or not seen.is_food:
        return False
    await find_it(user, seen, caption, event)
    return True


async def on_video(user: User, media: dict, caption: str, event: Event, count: bool) -> None:
    """Food in the video: find it. Anything else, or a caption asking to dub: dub it."""
    if "dub" in caption.lower() or (media.get("file_size") or 0) > dub.TELEGRAM_MAX_BYTES:
        await dub.start(user, media, True, event, count=count)
        return
    await telegram.send_chat_action(user.tg_chat_id, "typing")
    video = await telegram.download_file(media["file_id"])
    images = await frames(video, int(media.get("duration") or 0))
    seen = await look(images) if images else None
    if seen is not None and seen.is_food:
        await find_it(user, seen, caption, event)
        return
    await dub.start(user, media, True, event, count=count, clip=video)
