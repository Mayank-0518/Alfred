from types import SimpleNamespace as NS

from app import agent, dub, food, telegram


async def test_frames_of_unreadable_bytes_is_empty():
    assert await food.frames(b"not a video", 5) == []


def setup(monkeypatch, seen):
    calls = []

    async def look(images):
        return seen

    async def frames(video, duration):
        return [b"jpg"]

    async def download(file_id):
        return b"mp4"

    async def action(chat_id, a): ...

    async def plan(user, text, event_id):
        calls.append(("plan", text))

    async def start(user, media, is_video, event, count=True, clip=None):
        calls.append(("dub", clip))

    monkeypatch.setattr(food, "look", look)
    monkeypatch.setattr(food, "frames", frames)
    monkeypatch.setattr(telegram, "download_file", download)
    monkeypatch.setattr(telegram, "send_chat_action", action)
    monkeypatch.setattr(agent, "handle_user_text", plan)
    monkeypatch.setattr(dub, "start", start)
    return calls


USER, EVENT, MEDIA = NS(tg_chat_id=1), NS(id=9), {"file_id": "f", "duration": 10}


async def test_food_video_goes_to_the_planner(monkeypatch):
    seen = food.Look(is_food=True, dish="Biryani", cuisine="Hyderabadi", description="Rice")
    calls = setup(monkeypatch, seen)
    await food.on_video(USER, MEDIA, "near me?", EVENT, True)
    [(kind, text)] = calls
    assert kind == "plan" and "Biryani (Hyderabadi)" in text and '"near me?"' in text


async def test_other_video_is_dubbed_without_a_second_download(monkeypatch):
    calls = setup(monkeypatch, food.Look(is_food=False))
    await food.on_video(USER, MEDIA, "", EVENT, True)
    assert calls == [("dub", b"mp4")]


async def test_dub_caption_skips_the_look(monkeypatch):
    calls = setup(monkeypatch, None)
    await food.on_video(USER, MEDIA, "Dub this please", EVENT, True)
    assert calls == [("dub", None)]


def test_find_link_and_allowed_hosts():
    assert food.find_link("see https://www.instagram.com/reel/Dd1jL2EzlSY/?hvrq=x ok") == \
        "https://www.instagram.com/reel/Dd1jL2EzlSY/?hvrq=x"
    assert food.find_link("https://youtu.be/abc_12") == "https://youtu.be/abc_12"
    assert food.find_link("https://example.com/reel/x") is None
    assert food._allowed("https://scontent.cdninstagram.com/v/x.jpg")
    assert not food._allowed("https://evilcdninstagram.com/x.jpg")
    assert not food._allowed("http://www.instagram.com/reel/x")
    assert not food._allowed("https://db:5432/")


async def test_link_reads_caption_and_cover(monkeypatch):
    page = ('<meta property="og:title" content="Eat here &quot;📍@serious.slice&quot;" />'
            '<meta property="og:image" content="https://scontent.cdninstagram.com/c.jpg?a=1&amp;b=2" />')
    got = {}

    async def get(url, limit):
        got.setdefault("urls", []).append(url)
        return page.encode() if "instagram.com/reel" in url else b"jpg"

    async def look(images, post_text=""):
        got["look"] = (images, post_text)
        return food.Look(is_food=True, dish="Burrata pizza", cuisine="Italian", place="Serious Slice",
                         area="Indiranagar, Bengaluru")

    calls = setup(monkeypatch, None)
    monkeypatch.setattr(food, "_get", get)
    monkeypatch.setattr(food, "look", look)
    await food.on_link(USER, "https://www.instagram.com/reel/X/", EVENT)
    assert got["urls"][1] == "https://scontent.cdninstagram.com/c.jpg?a=1&b=2"
    assert got["look"] == ([b"jpg"], 'Eat here "📍@serious.slice"')
    [(kind, text)] = calls
    assert kind == "plan" and "Serious Slice in Indiranagar, Bengaluru" in text
