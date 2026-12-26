"""Sarvam model APIs through AsyncSarvamAI: Dictate, Saaras, language ID, Prism, translate, Bulbul.

Settings for each call: docs/design.md §6 and research/speech-and-language.md "Suggested call settings".
"""

import base64
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import httpx
from sarvamai import AsyncSarvamAI
from sarvamai.core.api_error import ApiError

from app.config import get_settings
from app.errors import PermanentError

log = logging.getLogger(__name__)

# Bulbul v4 personas, research/speech-and-language.md §3 (audition before the demo).
VOICE = {
    "hi-IN": "aparna_hi_customer", "en-IN": "aparna_en_companion", "bn-IN": "roopa_bn_conversational",
    "gu-IN": "pooja_gu_customer", "kn-IN": "sahana_kn_customer", "ml-IN": "nimisha_ml_companion",
    "mr-IN": "ishita_mr_conversational", "od-IN": "ipsita_or_customer", "pa-IN": "anand_pa_customer",
    "ta-IN": "nila_ta_customer", "te-IN": "kavitha_te_conversation",
}
CORE_LANGS = set(VOICE)  # the 11 languages with Mayura, Bulbul and language ID
FALLBACK_STATUSES = {408, 429, 500, 502, 503}
DICTATE_STYLE = {"preset": "clean", "rules": "Write times and amounts as digits, for example 5:30 and ₹800."}
DICTATE_CONTEXT = {"text": "Voice note to a day-planning assistant about bookings, times and places in India"}
DICTATE_OPTIONS = {"max_retries": 1, "timeout_in_seconds": 20}
AUDIO_MIME = "audio/ogg"

_client: AsyncSarvamAI | None = None


@dataclass
class Transcript:
    text: str  # empty means no speech was heard
    lang: str | None  # BCP-47 in our stored form (Odia is od-IN here)


class SpeechUnavailable(Exception):
    """Dictate and Saaras both failed; ask the user to type."""


def client() -> AsyncSarvamAI:
    global _client
    if _client is None:
        _client = AsyncSarvamAI(api_subscription_key=get_settings().sarvam_api_key)
    return _client


def _check_paid(e: Exception) -> None:
    """A 402 means the organisation is out of credits: never retry, tell the user the service is paused."""
    if isinstance(e, ApiError) and e.status_code == 402:
        log.error("Sarvam returned 402: credits used up")
        raise PermanentError("sarvam 402", user_message="service.paused") from e


@contextmanager
def _paid():
    try:
        yield
    except Exception as e:
        _check_paid(e)
        raise


def _transient(e: Exception) -> bool:
    if isinstance(e, ApiError):
        return e.status_code in FALLBACK_STATUSES
    return isinstance(e, httpx.TransportError)  # timeouts and dropped connections


def _dictate_lang(lang: str | None) -> str:
    return "or-IN" if lang == "od-IN" else (lang or "auto")


def _our_lang(code: str | None) -> str | None:
    return "od-IN" if code == "or-IN" else code


def _dictate_fields(lang: str | None, vocabulary: list[str]) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "language_code": _dictate_lang(lang), "mode": "codemix",
        "style": DICTATE_STYLE, "context": DICTATE_CONTEXT,
    }
    words = [{"word": w[:64]} for w in vocabulary if w]
    if words:  # an empty list would be sent as a field; leave it out instead
        fields["vocabulary"] = words
    return fields


async def transcribe_clip(audio: bytes, lang: str | None, vocabulary: list[str]) -> Transcript:
    """Dictate clip (≤ 29 s), falling back to Saaras v4 on overload. Raises SpeechUnavailable."""
    file = ("voice.ogg", audio, AUDIO_MIME)
    try:
        r = await client().dictate.transcribe(
            file=file, **_dictate_fields(lang, vocabulary), request_options=DICTATE_OPTIONS
        )
        if r.degraded:  # 200 with the raw transcript: usable, not billed
            log.info("dictate degraded: %s", r.degraded)
        return Transcript(text=r.text or "", lang=_our_lang(r.language_code))
    except Exception as e:
        _check_paid(e)
        if not _transient(e):
            log.warning("dictate failed without fallback: %s", type(e).__name__)
            raise SpeechUnavailable() from e
        log.warning("dictate unavailable (%s), trying saaras", getattr(e, "status_code", type(e).__name__))
    try:
        kw: dict[str, Any] = {"keyterms": [w[:64] for w in vocabulary if w][:50]} if vocabulary else {}
        r = await client().speech_to_text.transcribe(
            file=file, model="saaras:v4", mode="codemix", language_code=lang or "unknown",
            request_options=DICTATE_OPTIONS, **kw,
        )
        return Transcript(text=r.transcript or "", lang=_our_lang(r.language_code))
    except Exception as e:
        _check_paid(e)
        log.warning("saaras failed: %s", getattr(e, "status_code", type(e).__name__))
        raise SpeechUnavailable() from e


async def start_dictate_job(audio: bytes, lang: str | None, vocabulary: list[str], key: str) -> str:
    """Start a Dictate job for a long note. Returns the job ID. Raises SpeechUnavailable."""
    # Dictate jobs have no idempotency key and each POST is billed, so the SDK must not retry; `key` is
    # kept for the contract (the queue's source_id already stops a second start for the same note).
    try:
        r = await client().dictate.jobs.create(
            file=("voice.ogg", audio, AUDIO_MIME), **_dictate_fields(lang, vocabulary),
            request_options={"max_retries": 0, "timeout_in_seconds": 60},
        )
    except Exception as e:
        _check_paid(e)
        log.warning("dictate job start failed: %s", getattr(e, "status_code", type(e).__name__))
        raise SpeechUnavailable() from e
    return r.job_id


async def poll_dictate_job(job_id: str, delete: bool = True) -> Transcript | None:
    """None while running. When finished, returns the text and (unless delete=False) deletes the job.
    Callers that may retry after using the text pass delete=False and call delete_dictate_job when done."""
    with _paid():
        job = await client().dictate.jobs.get(job_id)
    if job.job_state not in ("Completed", "Failed"):
        return None
    failed = job.job_state == "Failed" or job.result is None
    if delete or failed:
        await delete_dictate_job(job_id)
    if failed:
        raise PermanentError("dictate job failed", user_message="voice.too_long_now")
    return Transcript(text=job.result.text or "", lang=_our_lang(job.result.language_code))


async def delete_dictate_job(job_id: str) -> None:
    """Delete a finished job (privacy: results are otherwise kept 7 days). Never raises."""
    try:
        await client().dictate.jobs.delete(job_id)
    except Exception:  # noqa: BLE001 - a leftover job expires by itself
        log.warning("dictate job delete failed")


async def identify_language(text: str) -> tuple[str | None, str | None]:
    """Returns (language code, script code such as Latn or Deva), or Nones if unsure."""
    with _paid():
        r = await client().text.identify_language(input=text[:1000])
    return r.language_code, r.script_code


async def decide(state: Any, questions: dict[str, dict]) -> dict[str, dict]:
    """Prism (`sarvam-prism`) decisions; returns the `answers` map."""
    with _paid():
        r = await client().decisions.create(model="sarvam-prism", state=state, questions=questions)
    return {k: v.model_dump() for k, v in r.answers.items()}


async def translate(text: str, lang: str, script: str) -> str:
    """English fragment to the user's language and script (Mayura, or Sarvam Translate)."""
    if lang == "en-IN":
        return text
    if lang in CORE_LANGS:
        kw: dict[str, Any] = {"model": "mayura:v1", "mode": "modern-colloquial", "speaker_gender": "Female"}
        if script == "Latn":  # leave output_script out otherwise: the SDK would send an explicit null
            kw["output_script"] = "roman"
    else:
        kw = {"model": "sarvam-translate:v1", "mode": "formal"}
    with _paid():
        r = await client().text.translate(
            input=text, source_language_code="en-IN", target_language_code=lang, **kw
        )
    return r.translated_text


async def speak(text: str, lang: str) -> bytes:
    """Bulbul v4 Flash, Ogg/Opus at 48 kHz, ready for sendVoice."""
    if lang not in VOICE:
        raise ValueError(f"no Bulbul voice for {lang}")
    with _paid():
        r = await client().text_to_speech.convert(
            text=text[:2500], language_code=lang, model="bulbul:v4-flash", speaker=VOICE[lang],
            output_audio_codec="opus", speech_sample_rate=48000, enable_preprocessing=True,
        )
    return base64.b64decode(r.audios[0])
