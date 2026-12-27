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
