"""Sarvam APIs package: fake AsyncSarvamAI client, fake translate; no real Sarvam call."""

import base64
from datetime import date, time
from types import SimpleNamespace as NS

import httpx
import pytest
from sarvamai.core.api_error import ApiError
from sqlalchemy import select

from app import db, i18n, sarvam
from app.errors import PermanentError
from scripts import warm_translations


class Recorder:
    """An async method that records its kwargs and returns (or raises) the next queued result."""

    def __init__(self, *results):
        self.results, self.calls = list(results), []

    async def __call__(self, *args, **kw):
        self.calls.append((args, kw))
        r = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(r, BaseException):
            raise r
        return r


def fake_client(monkeypatch, **groups):
    c = NS(
        dictate=NS(
            transcribe=Recorder(None),
            jobs=NS(create=Recorder(None), get=Recorder(None), delete=Recorder(None)),
        ),
        speech_to_text=NS(transcribe=Recorder(None)),
        text=NS(translate=Recorder(None), identify_language=Recorder(None)),
        decisions=NS(create=Recorder(None)),
        text_to_speech=NS(convert=Recorder(None)),
    )
    for path, rec in groups.items():
        obj = c
        *parents, last = path.split("__")
        for p in parents:
            obj = getattr(obj, p)
        setattr(obj, last, rec)
    monkeypatch.setattr(sarvam, "_client", c)
    return c


def dictated(text="kal 5 baje", lang="hi-IN", degraded=None):
    return NS(text=text, language_code=lang, degraded=degraded)


# --- speech -----------------------------------------------------------------------------------------


async def test_dictate_clip_settings_and_odia_mapping(monkeypatch):
    c = fake_client(monkeypatch, dictate__transcribe=Recorder(dictated("ok", "or-IN")))
    tr = await sarvam.transcribe_clip(b"ogg", "od-IN", ["Indiranagar"])
    assert tr == sarvam.Transcript("ok", "od-IN")
    kw = c.dictate.transcribe.calls[0][1]
    assert kw["language_code"] == "or-IN" and kw["mode"] == "codemix"
    assert kw["style"]["preset"] == "clean" and "digits" in kw["style"]["rules"]
    assert kw["vocabulary"] == [{"word": "Indiranagar"}] and kw["context"]["text"]
    assert kw["request_options"] == {"max_retries": 1, "timeout_in_seconds": 20}
    assert kw["file"] == ("voice.ogg", b"ogg", "audio/ogg")


async def test_dictate_auto_for_unknown_language_and_degraded_is_fine(monkeypatch):
    c = fake_client(monkeypatch, dictate__transcribe=Recorder(dictated("raw", None, degraded="llm_timeout")))
    assert await sarvam.transcribe_clip(b"ogg", None, []) == sarvam.Transcript("raw", None)
    kw = c.dictate.transcribe.calls[0][1]
    assert kw["language_code"] == "auto" and "vocabulary" not in kw
    assert c.speech_to_text.transcribe.calls == []


@pytest.mark.parametrize(
    "err", [ApiError(status_code=s) for s in (503, 500, 502, 408, 429)] + [httpx.ReadTimeout("slow")]
)
async def test_dictate_overload_falls_back_to_saaras(monkeypatch, err):
    c = fake_client(
        monkeypatch,
        dictate__transcribe=Recorder(err),
        speech_to_text__transcribe=Recorder(NS(transcript="saaras text", language_code="od-IN")),
    )
    assert await sarvam.transcribe_clip(b"ogg", "od-IN", ["Mainland China"]) == sarvam.Transcript(
        "saaras text", "od-IN"
    )
    kw = c.speech_to_text.transcribe.calls[0][1]
    assert kw["model"] == "saaras:v4" and kw["mode"] == "codemix" and kw["language_code"] == "od-IN"
    assert kw["keyterms"] == ["Mainland China"]


async def test_saaras_unknown_language(monkeypatch):
    c = fake_client(
        monkeypatch,
        dictate__transcribe=Recorder(ApiError(status_code=503)),
        speech_to_text__transcribe=Recorder(NS(transcript="x", language_code=None)),
    )
    await sarvam.transcribe_clip(b"ogg", None, [])
    assert c.speech_to_text.transcribe.calls[0][1]["language_code"] == "unknown"


async def test_dictate_400_does_not_fall_back(monkeypatch):
    c = fake_client(monkeypatch, dictate__transcribe=Recorder(ApiError(status_code=400)))
    with pytest.raises(sarvam.SpeechUnavailable):
        await sarvam.transcribe_clip(b"ogg", "hi-IN", [])
    assert c.speech_to_text.transcribe.calls == []


async def test_both_down_raises_speech_unavailable(monkeypatch):
    fake_client(
        monkeypatch,
        dictate__transcribe=Recorder(ApiError(status_code=503)),
        speech_to_text__transcribe=Recorder(ApiError(status_code=503)),
    )
    with pytest.raises(sarvam.SpeechUnavailable):
        await sarvam.transcribe_clip(b"ogg", "hi-IN", [])


@pytest.mark.parametrize("where", ["dictate", "saaras"])
async def test_402_is_permanent_service_paused(monkeypatch, where):
    first = ApiError(status_code=402) if where == "dictate" else ApiError(status_code=503)
    fake_client(
        monkeypatch,
        dictate__transcribe=Recorder(first),
        speech_to_text__transcribe=Recorder(ApiError(status_code=402)),
    )
    with pytest.raises(PermanentError) as e:
        await sarvam.transcribe_clip(b"ogg", "hi-IN", [])
    assert e.value.user_message == "service.paused"


async def test_402_on_every_other_call(monkeypatch):
    paid = ApiError(status_code=402)
    fake_client(
        monkeypatch,
        text__translate=Recorder(paid),
        text__identify_language=Recorder(paid),
        decisions__create=Recorder(paid),
        text_to_speech__convert=Recorder(paid),
        dictate__jobs__create=Recorder(paid),
        dictate__jobs__get=Recorder(paid),
    )
    for call in (
        sarvam.translate("hi", "hi-IN", "native"),
        sarvam.identify_language("kal milte hain"),
        sarvam.decide("s", {}),
        sarvam.speak("hi", "hi-IN"),
        sarvam.start_dictate_job(b"ogg", "hi-IN", [], key="k"),
        sarvam.poll_dictate_job("j"),
    ):
        with pytest.raises(PermanentError, match="402"):
            await call


async def test_dictate_job_start_poll_and_delete(monkeypatch):
    c = fake_client(
        monkeypatch,
        dictate__jobs__create=Recorder(NS(job_id="job_1")),
        dictate__jobs__get=Recorder(
            NS(job_state="Running", result=None),
            NS(job_state="Completed", result=NS(text="long note", language_code="or-IN")),
        ),
    )
    assert await sarvam.start_dictate_job(b"ogg", "od-IN", [], key="src") == "job_1"
    kw = c.dictate.jobs.create.calls[0][1]
    assert kw["language_code"] == "or-IN" and kw["request_options"]["max_retries"] == 0
    assert await sarvam.poll_dictate_job("job_1") is None
    assert c.dictate.jobs.delete.calls == []
    assert await sarvam.poll_dictate_job("job_1") == sarvam.Transcript("long note", "od-IN")
    assert c.dictate.jobs.delete.calls == [(("job_1",), {})]


async def test_dictate_job_failed_is_permanent(monkeypatch):
    c = fake_client(monkeypatch, dictate__jobs__get=Recorder(NS(job_state="Failed", result=None)))
    with pytest.raises(PermanentError) as e:
        await sarvam.poll_dictate_job("j")
    assert e.value.user_message == "voice.too_long_now" and c.dictate.jobs.delete.calls


async def test_dictate_job_start_down(monkeypatch):
    fake_client(monkeypatch, dictate__jobs__create=Recorder(ApiError(status_code=503)))
    with pytest.raises(sarvam.SpeechUnavailable):
        await sarvam.start_dictate_job(b"ogg", "hi-IN", [], key="k")


# --- text, decisions, voice ---------------------------------------------------------------------------


async def test_identify_language_and_decide(monkeypatch):
    answer = NS(model_dump=lambda: {"type": "noul", "noul": 0.95})
    c = fake_client(
        monkeypatch,
        text__identify_language=Recorder(NS(language_code="hi-IN", script_code="Latn")),
        decisions__create=Recorder(NS(answers={"approve": answer})),
    )
    assert await sarvam.identify_language("kal 5 baje") == ("hi-IN", "Latn")
    assert await sarvam.decide({"a": 1}, {"approve": {"type": "noul"}}) == {
        "approve": {"type": "noul", "noul": 0.95}
    }
    assert c.decisions.create.calls[0][1]["model"] == "sarvam-prism"


async def test_translate_models_and_scripts(monkeypatch):
    c = fake_client(monkeypatch, text__translate=Recorder(NS(translated_text="T")))
    assert await sarvam.translate("Hi", "en-IN", "Latn") == "Hi"
    assert c.text.translate.calls == []
    await sarvam.translate("Hi", "hi-IN", "Latn")
    await sarvam.translate("Hi", "ta-IN", "native")
    await sarvam.translate("Hi", "as-IN", "native")
    roman, native, other = (call[1] for call in c.text.translate.calls)
    assert (
        roman["model"] == "mayura:v1"
        and roman["mode"] == "modern-colloquial"
        and roman["output_script"] == "roman"
    )
    assert native["model"] == "mayura:v1" and "output_script" not in native
    assert (
        other["model"] == "sarvam-translate:v1" and other["mode"] == "formal" and "output_script" not in other
    )
    assert other["source_language_code"] == "en-IN" and other["target_language_code"] == "as-IN"


async def test_speak(monkeypatch):
    c = fake_client(
        monkeypatch, text_to_speech__convert=Recorder(NS(audios=[base64.b64encode(b"OggS").decode()]))
    )
    assert await sarvam.speak("x" * 3000, "od-IN") == b"OggS"
    kw = c.text_to_speech.convert.calls[0][1]
    assert (
        len(kw["text"]) == 2500 and kw["speaker"] == "ipsita_or_customer" and kw["language_code"] == "od-IN"
    )
    assert (kw["model"], kw["output_audio_codec"], kw["speech_sample_rate"], kw["enable_preprocessing"]) == (
        "bulbul:v4-flash",
        "opus",
        48000,
        True,
    )
    with pytest.raises(ValueError):
        await sarvam.speak("x", "as-IN")


# --- i18n -------------------------------------------------------------------------------------------


async def rows():
    async with db.session() as s:
        return {
            (r.key, r.lang, r.script): r.text for r in (await s.execute(select(db.Translation))).scalars()
        }


def bracket(calls):
    async def fake(text, lang, script):
        calls.append(text)
        return f"<{text}>"

    return fake


async def test_t_english_needs_no_translation(monkeypatch):
    monkeypatch.setattr(sarvam, "translate", Recorder(RuntimeError("must not be called")))
    assert (
        await i18n.t("plan.header", "en-IN", "Latn", date="Sunday, 27 December")
        == "Your plan for Sunday, 27 December"
    )
    assert await i18n.t("plan.header", None, "Latn", date="x") == "Your plan for x"


async def test_t_translates_whole_sentence_keeps_placeholders_and_caches(monkeypatch):
    calls = []
    monkeypatch.setattr(sarvam, "translate", bracket(calls))
    out = await i18n.t("approval.ask", "hi-IN", "Latn", place="Toit", n=2, date="kal", time="17:00")
    assert calls == ["Shall I call <x0> and book a table for <x1> on <x2> at <x3>?"]
    assert out == "<Shall I call Toit and book a table for 2 on kal at 17:00?>"
    assert (await rows())[("approval.ask", "hi-IN", "Latn")] == (
        "<Shall I call {place} and book a table for {n} on {date} at {time}?>"
    )
    calls.clear()
    await i18n.t("approval.ask", "hi-IN", "Latn", place="A", n=1, date="d", time="t")
    assert calls == []  # served from the cache
    await i18n.t("approval.ask", "hi-IN", "native", place="A", n=1, date="d", time="t")
    assert calls  # another script is another cache row


async def test_t_missing_value_is_tolerated(monkeypatch):
    assert await i18n.t("booking.declined", "en-IN", "Latn", phone="+91") == (
        "{place} couldn't give a table. You can call them: +91"
    )


async def test_t_falls_back_to_english_and_does_not_store(monkeypatch):
    monkeypatch.setattr(sarvam, "translate", Recorder(PermanentError("402", user_message="service.paused")))
    assert await i18n.t("booking.declined", "ta-IN", "native", place="Toit", phone="+91") == (
        "Toit couldn't give a table. You can call them: +91"
    )
    assert await rows() == {}


def test_every_template_formats_with_its_placeholders():
    for key, text in i18n.TEMPLATES.items():
        names = set(i18n._PLACEHOLDER.findall(text))
        assert "{" not in i18n._fill(text, dict.fromkeys(names, "v")), key


def test_fmt_date_and_time():
    d = date(2026, 12, 27)  # a Sunday
    assert i18n.fmt_date(d, "en-IN") == "Sunday, 27 December"
    assert i18n.fmt_date(d, "hi-IN") == "रविवार, 27 दिसंबर"
    assert i18n.fmt_date(d, "as-IN") == "Sunday, 27 December"
    for lang in i18n.LANGUAGES:
        assert i18n.fmt_date(date(2026, 1, 5), lang)  # Monday, January: every table has 7 + 12 names
        days, months = i18n._NAMES[lang]
        assert (len(days), len(months)) == (7, 12)
    assert i18n.fmt_time(time(7, 5), "ta-IN") == "07:05"


# --- warm script --------------------------------------------------------------------------------------


async def test_warm_fills_cache_and_skips_cached(monkeypatch):
    monkeypatch.setattr(i18n, "TEMPLATES", {"a": "Hello {name}!", "b": "Bye"})
    await i18n.store_template("a", "hi-IN", "native", "cached {name}")
    calls = []
    stored, failed = await warm_translations.warm(bracket(calls), interval=0)
    assert (stored, failed) == (2 * 11 - 1, 0)  # 2 keys x (10 native + Hindi Latn), one cached
    r = await rows()
    assert r[("a", "hi-IN", "native")] == "cached {name}"
    assert r[("a", "hi-IN", "Latn")] == "<Hello {name}!>"
    assert ("b", "en-IN", "native") not in r and ("b", "ta-IN", "Latn") not in r
    assert await warm_translations.warm(bracket(calls), interval=0) == (0, 0)


async def test_warm_stops_on_402(monkeypatch):
    monkeypatch.setattr(i18n, "TEMPLATES", {"b": "Bye"})
    with pytest.raises(PermanentError):
        await warm_translations.warm(
            Recorder(PermanentError("402", user_message="service.paused")), interval=0
        )


async def test_translate_template_reorders_and_falls_back_when_a_token_is_lost():
    async def reorder(text, lang, script):  # verb last, as in Hindi
        return "<x1> ko <x0> pe call karun?" if "<x0>" in text else f"[{text}]"

    i18n.TEMPLATES["_test.two"] = "Call {place} for {n}?"
    try:
        out = await i18n.translate_template("_test.two", "hi-IN", "Latn", reorder)
        assert out == "{n} ko {place} pe call karun?"

        async def lossy(text, lang, script):
            return "lost" if "<x0>" in text else f"[{text}]"

        assert await i18n.translate_template("_test.two", "hi-IN", "Latn", lossy) == (
            "[Call] {place} [for] {n}?"
        )
    finally:
        del i18n.TEMPLATES["_test.two"]
