import json
from datetime import timedelta
from types import SimpleNamespace as NS

import pytest
from sarvamai.errors import PaymentRequiredError
from sqlalchemy import select

from app import db, food, i18n, photos, telegram
from app.db import Event, PlanItem
from app.errors import PermanentError
from app.ist import IST, now_utc
from tests.conftest import make_user


class FakeDocAi:
    def __init__(self, statuses, result=None, annotations=None):
        self.statuses, self.result, self.annotations = list(statuses), result or {}, annotations or {}
        self.extract_kwargs = None

    async def extract(self, **kw):
        self.extract_kwargs = kw
        return NS(job_id="J1", status="pending", run_id="r")

    async def get_status(self, job_id):
        return NS(status=self.statuses.pop(0))

    async def get_results(self, job_id):
        return NS(result=self.result, annotations=self.annotations)


class FakeChat:
    def __init__(self, content):
        self.content, self.kwargs = content, None

    async def completions_v2(self, **kw):
        self.kwargs = kw
        return NS(choices=[NS(message=NS(content=self.content))])


@pytest.fixture(autouse=True)
def not_food(monkeypatch):
    async def no(*a):
        return False

    monkeypatch.setattr(food, "on_photo", no)


@pytest.fixture
def sent(monkeypatch):
    out = []

    async def t(key, lang, script, **values):
        return key + (json.dumps(values, sort_keys=True) if values else "")

    async def send(chat_id, text, buttons=None):
        out.append((text, buttons))
        return 1

    async def edit(chat_id, message_id, text, buttons=None):
        out.append(("edit:" + text, buttons))

    async def download(file_id):
        return b"jpeg"

    monkeypatch.setattr(i18n, "t", t)
    monkeypatch.setattr(i18n, "fmt_date", lambda d, lang: d.isoformat())
    monkeypatch.setattr(i18n, "fmt_time", lambda t_, lang: t_.strftime("%H:%M"))
    monkeypatch.setattr(telegram, "send_message", send)
    monkeypatch.setattr(telegram, "edit_message", edit)
    monkeypatch.setattr(telegram, "download_file", download)
    return out


def use(monkeypatch, doc_ai, chat=None):
    monkeypatch.setattr(photos, "_client", NS(doc_ai=doc_ai, chat=chat))


async def doc_events():
    async with db.session() as s:
        q = select(Event).where(Event.kind == "doc_job").order_by(Event.id)
        return (await s.execute(q)).scalars().all()


async def test_start_submits_and_queues_poll(monkeypatch, sent):
    user = await make_user()
    fake = FakeDocAi([])
    use(monkeypatch, fake)
    await photos.start(user, "F", "U1", NS(id=1))
    assert sent[0][0] == "photo.reading"
    assert fake.extract_kwargs["idempotency_key"] == "tg-U1-1"
    assert fake.extract_kwargs["mode"] == "basic"
    (ev,) = await doc_events()
    assert ev.source_id == "doc:J1:1" and ev.payload["job_id"] == "J1" and ev.run_after > now_utc()


async def test_start_limit(monkeypatch, sent):
    user = await make_user()
    monkeypatch.setattr(photos.get_settings(), "limit_photos", 1)
    use(monkeypatch, FakeDocAi([]))
    await photos.start(user, "F", "U1", NS(id=1))
    await photos.start(user, "F", "U2", NS(id=2))
    assert sent[-1][0] == "limit.photos"
    assert len(await doc_events()) == 1


async def test_start_retry_does_not_count_or_say_reading_again(monkeypatch, sent):
    user = await make_user()
    monkeypatch.setattr(photos.get_settings(), "limit_photos", 1)
    use(monkeypatch, FakeDocAi([]))
    await photos.start(user, "F", "U1", NS(id=1))
    sent.clear()
    await photos.start(user, "F", "U1", NS(id=1), count=False)  # a retry of the same event
    assert sent == []  # no second "Reading…", and not refused by the limit of 1


async def test_start_402_pauses(monkeypatch, sent):
    user = await make_user()

    class Broke(FakeDocAi):
        async def extract(self, **kw):
            raise PaymentRequiredError(body={})

    use(monkeypatch, Broke([]))
    with pytest.raises(PermanentError) as e:
        await photos.start(user, "F", "U1", NS(id=1))
    assert e.value.user_message == "service.paused"


def poll_event(user, started=None):
    started = started or now_utc()
    return NS(payload={"job_id": "J1", "user_id": user.id, "n": 1, "started": started.isoformat(),
                       "date": "2026-12-26"})


async def test_poll_requeues_then_times_out(monkeypatch, sent):
    user = await make_user()
    use(monkeypatch, FakeDocAi(["running", "running"]))
    await photos.handle_doc_job(poll_event(user))
    assert [e.source_id for e in await doc_events()] == ["doc:J1:2"]
    with pytest.raises(PermanentError):
        await photos.handle_doc_job(poll_event(user, now_utc() - timedelta(seconds=91)))


async def test_completed_makes_draft_and_tap_adds(monkeypatch, sent):
    user = await make_user()
    result = {"is_event_document": True, "title": "Riya weds Arjun", "date": "5 Jan", "start_time": "7 PM",
              "venue_name": "Palace Grounds", "reference": "blurry"}
    ann = {k: {"confidence": 0.9} for k in result} | {"reference": {"confidence": 0.3}}
    chat = FakeChat(json.dumps({"title": "Riya weds Arjun", "date": "2027-01-05", "start": "19:00",
                                "end": None, "place_name": "Palace Grounds"}))
    use(monkeypatch, FakeDocAi(["completed"], result, ann), chat)
    await photos.handle_doc_job(poll_event(user))

    assert chat.kwargs["model"] == "sarvam-105b" and chat.kwargs["reasoning_effort"] == "low"
    sent_fields = json.loads(chat.kwargs["messages"][1]["content"])
    assert "reference" not in sent_fields and sent_fields["date"] == "5 Jan"
    async with db.session() as s:
        (item,) = (await s.execute(select(PlanItem))).scalars().all()
    assert (item.status, item.source) == ("draft", "photo")
    assert item.starts_at.astimezone(IST).strftime("%Y-%m-%d %H:%M") == "2027-01-05 19:00"
    text, buttons = sent[-1]
    assert text.startswith("photo.draft") and '"time": "19:00"' in text
    assert buttons == [[("photo.add", f"ph:{item.id}:y"), ("photo.discard", f"ph:{item.id}:n")]]

    other = await make_user(tg_user_id=222)
    await photos.on_draft_tap(other, item.id, True, 1, 9)  # not the owner: ignored
    await photos.on_draft_tap(user, item.id, True, 1, 9)
    assert sent[-1] == ("edit:photo.added", None)
    async with db.session() as s:
        assert (await s.get(PlanItem, item.id)).status == "planned"


async def test_tap_discard_deletes(monkeypatch, sent):
    user = await make_user()
    async with db.session() as s, s.begin():
        item = PlanItem(user_id=user.id, title="x", starts_at=now_utc(), status="draft", source="photo")
        s.add(item)
        await s.flush()
        item_id = item.id
    await photos.on_draft_tap(user, item_id, False, 1, 9)
    assert sent[-1] == ("edit:photo.discarded", None)
    async with db.session() as s:
        assert await s.get(PlanItem, item_id) is None


async def test_not_an_event(monkeypatch, sent):
    user = await make_user()
    use(monkeypatch, FakeDocAi(["completed"], {"is_event_document": False, "date": None},
                               {"is_event_document": {"confidence": 0.95}}))
    await photos.handle_doc_job(poll_event(user))
    assert sent[-1][0] == "photo.no_event"


async def test_bad_model_json_is_no_event(monkeypatch, sent):
    user = await make_user()
    result = {"is_event_document": True, "date": "someday"}
    use(monkeypatch, FakeDocAi(["completed"], result, {k: {"confidence": 0.9} for k in result}),
        FakeChat('{"title": "x", "date": "soon", "start": "?", "end": null, "place_name": null}'))
    await photos.handle_doc_job(poll_event(user))
    assert sent[-1][0] == "photo.no_event"
