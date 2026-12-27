"""Food in a reel, photo or link: DeepSeek V4.1 Flash on Sarvam Token Factory names the dish and the place,
and the planner finds where to eat it.

Nothing is written to disk: the video sits in an anonymous in-memory file (memfd) only while ffmpeg reads
frames from it, and frames come back through a pipe. The model reads images, not video, so we send frames.
"""

import asyncio
import base64
import html
import json
import logging
import os
import re
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, ValidationError

from app import agent, dub, i18n, sarvam, telegram
from app.db import Event, User
from app.photos import _sarvam_errors

log = logging.getLogger("food")

VISION_MODEL = "deepseekv4.1-flash-1214"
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
        "place": {"type": "string", "description": "Restaurant or cafe named on screen or in the post"},
        "area": {"type": "string", "description": "Neighbourhood and city named, or empty"},
    },
    "required": ["is_food", "dish", "cuisine", "description", "place", "area"],
    "additionalProperties": False,
}
LOOK_PROMPT = (
    "These are frames from a short video or a photo a user in India sent. Say whether food or drink is "
    "clearly the subject. If it is, name the most likely dish as people in India would order it, its "
    "cuisine, and describe it in one or two sentences. Use on-screen text such as a dish or restaurant name "
    "if you can read it, and the post's text if given: a handle such as 📍@serious.slice names the place "
    "(write it as Serious Slice). Reply with JSON only."
)
LINK_HOSTS = {"instagram.com", "www.instagram.com", "youtube.com", "www.youtube.com", "m.youtube.com",
              "youtu.be"}
IMAGE_HOSTS = ("cdninstagram.com", "fbcdn.net", "ytimg.com")
LINK_RE = re.compile(r"https://(?:www\.|m\.)?(?:instagram\.com/(?:[\w.]+/)?(?:reel|reels|p)/|youtube\.com/shorts/"
                     r"|youtu\.be/)[\w-]+[^\s]*")
MAX_PAGE_BYTES = 3_000_000
MAX_IMAGE_BYTES = 5_000_000


class Look(BaseModel):
    is_food: bool
    dish: str = ""
    cuisine: str = ""
    description: str = ""
    place: str = ""
    area: str = ""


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


async def look(images: list[bytes], post_text: str = "") -> Look | None:
    """The vision model looks at the images (and the post's text); None if the answer doesn't parse."""
    props = LOOK_SCHEMA["properties"].items()
    fields = "; ".join(f"{k}: {v.get('description', v['type'])}" for k, v in props)
    prompt = f"{LOOK_PROMPT} JSON keys: {fields}."
    if post_text:
        prompt += f"\n\nThe post's text: {post_text[:1500]}"
    content: list[dict] = [{"type": "text", "text": prompt}] + [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(i).decode()}}
        for i in images
    ]
    raw = ""
    for _ in range(2):  # one retry if the answer is not valid JSON
        async with _sarvam_errors():
            resp = await sarvam.client().chat.completions_v2(
                # Picked over gemma4 (which loops on blank lines now and then) after a side-by-side test;
                # kimi-k3.1-pro reads video but is a provisioned beta, not enabled for most organisations.
                model=VISION_MODEL,
                reasoning_effort="low",
                max_tokens=1500,  # reasoning tokens count too
                messages=[{"role": "user", "content": content}],
                response_format={"type": "json_object"},
            )
        raw = resp.choices[0].message.content or ""
        try:  # tolerate a code fence or a sentence around the JSON
            return Look.model_validate_json(raw[raw.find("{"): raw.rfind("}") + 1])
        except ValidationError:
            continue
    log.warning("food look did not validate: %r", raw[:200])
    return None


async def find_it(user: User, seen: Look, caption: str, event: Event) -> None:
    """Hand the dish to the planner as the user's request, so search, choice and booking work as usual."""
    request = (f"I sent a photo or reel of food. It looks like {seen.dish} ({seen.cuisine}): "
               f"{seen.description} ")
    if seen.place:
        where = f" in {seen.area}" if seen.area else ""
        request += (f"The post names the place: {seen.place}{where}. Tell me briefly what the dish is, then "
                    "search for that place by name. If no result has that name, it may be too new for the "
                    "map: say so, look up its address with web search, and also show the nearest places "
                    "serving the dish.")
    else:
        request += ("Tell me briefly what the dish is, then find the nearest places that serve it: search"
                    " with the dish's key word (for example biryani, momos, dosa)"
                    " and leave out places that clearly don't serve it.")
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


def find_link(text: str) -> str | None:
    m = LINK_RE.search(text)
    return m.group(0) if m else None


def _allowed(url: str) -> bool:
    parts = urlsplit(url)
    host = parts.hostname or ""
    return parts.scheme == "https" and (
        host in LINK_HOSTS or any(host == h or host.endswith("." + h) for h in IMAGE_HOSTS)
    )


async def _get(url: str, limit: int) -> bytes | None:
    """GET a public URL, following redirects only to allowed hosts (never internal addresses)."""
    async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "Mozilla/5.0"}) as http:
        for _ in range(4):
            if not _allowed(url):
                return None
            async with http.stream("GET", url) as r:
                if r.is_redirect:
                    url = urljoin(url, r.headers.get("location", ""))
                    continue
                if r.status_code != 200:
                    return None
                body = b""
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > limit:
                        return None
                return body
    return None


def _meta(page: str, prop: str) -> str:
    m = re.search(rf'<meta property="{prop}" content="([^"]*)"', page)
    return html.unescape(m.group(1)) if m else ""


async def on_link(user: User, url: str, event: Event) -> None:
    """An Instagram or YouTube link: read its public preview (caption and cover image), never the video."""
    await telegram.send_chat_action(user.tg_chat_id, "typing")
    try:
        page = (await _get(url, MAX_PAGE_BYTES) or b"").decode("utf-8", "replace")
        image_url = _meta(page, "og:image")
        image = await _get(image_url, MAX_IMAGE_BYTES) if image_url else None
    except httpx.HTTPError:
        page, image = "", None
    post_text = _meta(page, "og:title") or _meta(page, "og:description")
    seen = await look([image] if image else [], post_text) if (image or post_text) else None
    if seen is None or not (seen.is_food or seen.place):
        text = await i18n.t("link.unreadable", user.lang, user.script)
        await telegram.send_message(user.tg_chat_id, text)
        return
    await find_it(user, seen, "", event)
