# ruff: noqa: F811 - `sent` is a pytest fixture imported from test_photos
from types import SimpleNamespace as NS

import httpx
import pydantic
import pytest
from sarvamai.types import DubbingStartResponse as NS_START
from sqlalchemy import select

from app import db, dub, sarvam, telegram
from app.db import Event
from app.errors import PermanentError
from app.ist import now_utc
from tests.conftest import make_user
from tests.test_photos import sent  # noqa: F401 - fixture


class FakeDubbing:
    def __init__(self, live=(), exports=()):
        self.live, self.exports, self.created = list(live), list(exports), None

    async def create(self, **kw):
        self.created = kw
        return NS(data=NS(job_id="D1", upload_url="https://blob/up"))

    async def upload(self, url, clip, content_type=None):
        self.uploaded = (url, clip, content_type)

    async def start(self, job_id):
        self.started = job_id
        # What sarvamai 0.1.52 raises on the live API's 2xx reply.
        pydantic.TypeAdapter(NS_START).validate_python({"project_id": job_id, "task_submitted": True})

    async def get_live_status(self, job_id):
        return NS(data=NS(status=self.live.pop(0), error_message=None))

    async def get_export_status(self, job_id):
        return NS(data=NS(exports=self.exports))


def use(monkeypatch, fake):
    monkeypatch.setattr(sarvam, "client", lambda: NS(dubbing=fake))


async def dub_events():
    async with db.session() as s:
        return (await s.execute(select(Event).where(Event.kind == "dub_job"))).scalars().all()


def test_targets_map_odia_and_refuse_text_only_languages():
    assert dub.target_for("od-IN") == "or-IN"
    assert dub.target_for("as-IN") == "as-IN"
    assert dub.target_for("ur-IN") is None


async def test_start_refuses_unsupported_language_and_long_clips(monkeypatch, sent):
    use(monkeypatch, fake := FakeDubbing())
    urdu = await make_user(lang="ur-IN")
    await dub.start(urdu, {"file_id": "f", "duration": 5}, True, NS(id=1))
    hindi = await make_user(tg_user_id=222, lang="hi-IN")
    await dub.start(hindi, {"file_id": "f", "duration": 61}, True, NS(id=2))
    assert [t for t, _ in sent] == ["dub.unsupported", 'dub.too_long{"max": 60}']
    assert fake.created is None


async def test_start_creates_uploads_starts_and_queues_poll(monkeypatch, sent):
    use(monkeypatch, fake := FakeDubbing())
    user = await make_user(lang="od-IN")
    await dub.start(user, {"file_id": "f", "duration": 20}, True, NS(id=7))
    assert fake.created["target_language_codes"] == ["or-IN"]
    assert fake.created["export_options"] == ["video"] and fake.created["voice_cloning"] is True
    assert fake.uploaded[:2] == ("https://blob/up", b"jpeg") and fake.started == "D1"
    [ev] = await dub_events()
    assert ev.payload["job_id"] == "D1" and ev.payload["video"] is True
    assert sent[0][0] == "dub.working"


async def test_start_failure_is_permanent_so_no_second_paid_job(monkeypatch, sent):
    fake = FakeDubbing()

    async def boom(job_id):
        raise httpx.ConnectError("down")

    fake.start = boom
    use(monkeypatch, fake)
    user = await make_user(lang="hi-IN")
    with pytest.raises(PermanentError) as e:
        await dub.start(user, {"file_id": "f", "duration": 5}, False, NS(id=8))
    assert e.value.user_message == "dub.failed"


async def test_poll_requeues_then_sends_the_dub(monkeypatch, sent):
    done = NS(status="completed", download_url="https://blob/out.mp4")
    use(monkeypatch, FakeDubbing(live=["in_progress", "completed"], exports=[done]))
    user = await make_user(lang="hi-IN")
    payload = {"job_id": "D1", "user_id": user.id, "n": 1, "video": True, "started": now_utc().isoformat()}
    await dub.handle_dub_job(NS(payload=payload))
    assert len(await dub_events()) == 1  # polled again later

    calls = []

    async def call(method, *, files=None, **params):
        calls.append((method, files))

    class Http:
        def __init__(self, **kw): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): ...
        async def get(self, url):
            return httpx.Response(200, content=b"mp4", request=httpx.Request("GET", url))

    monkeypatch.setattr(telegram, "call", call)
    monkeypatch.setattr(dub.httpx, "AsyncClient", Http)
    await dub.handle_dub_job(NS(payload=payload))
    assert calls == [("sendVideo", {"video": ("dub.mp4", b"mp4", "video/mp4")})]


async def test_poll_failed_job_tells_user(monkeypatch, sent):
    use(monkeypatch, FakeDubbing(live=["failed"]))
    user = await make_user()
    payload = {"job_id": "D1", "user_id": user.id, "n": 1, "video": False, "started": now_utc().isoformat()}
    with pytest.raises(PermanentError) as e:
        await dub.handle_dub_job(NS(payload=payload))
    assert e.value.user_message == "dub.failed"
