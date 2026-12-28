"""Fixed message templates and the translation cache (Sarvam APIs package; docs/design.md §9).

TEMPLATES is the shared catalogue (Foundation contract): every user-facing fixed message comes from here, so
times, booking status and phone numbers are never reworded by a model. Values in {braces} are filled in by
code after translation; only the text around them is translated. Adding a key: add it here with English text.
"""

import logging
import re
from collections.abc import Awaitable, Callable
from datetime import date
from datetime import time as dtime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app import db, sarvam

log = logging.getLogger(__name__)

LANGUAGES = {
    "en-IN": "English", "hi-IN": "हिन्दी", "bn-IN": "বাংলা", "gu-IN": "ગુજરાતી", "kn-IN": "ಕನ್ನಡ",
    "ml-IN": "മലയാളം", "mr-IN": "मराठी", "od-IN": "ଓଡ଼ିଆ", "pa-IN": "ਪੰਜਾਬੀ", "ta-IN": "தமிழ்",
    "te-IN": "తెలుగు",
    # Sarvam Translate and speech-to-text only: replies are text, the morning plan has no voice note.
    "as-IN": "অসমীয়া", "ur-IN": "اردو", "ne-IN": "नेपाली", "kok-IN": "कोंकणी", "ks-IN": "کٲشُر",
    "sd-IN": "سنڌي", "sa-IN": "संस्कृतम्", "sat-IN": "ᱥᱟᱱᱛᱟᱲᱤ", "mni-IN": "ꯃꯤꯇꯩꯂꯣꯟ", "brx-IN": "बड़ो",
    "mai-IN": "मैथिली", "doi-IN": "डोगरी",
}

TEMPLATES: dict[str, str] = {
    # onboarding and help
    "welcome": "Hi, I'm Alfred! I plan your day and can phone a restaurant to book a table once you approve. "
               "Send a text or a voice note in any Indian language, for example: "
               "\"Dinner for 2 tomorrow at 8 in Indiranagar, under ₹800\". "
               "Calls are made by an AI assistant. /forget deletes your data.",
    "ask_area": "Which area do you usually plan around? For example: Indiranagar, Bengaluru.",
    "help": "Tell me what you want to do and when, by text or voice. Commands: /plan today's plan, "
            "/plan_time 08:00 morning plan time, /plan_off stop the morning plan, /language, /forget. "
            "Send a short video or audio clip and I'll dub it into your language.",
    "language.pick": "Choose your language:",
    "language.set": "Done. I'll reply in this language.",
    "plan_time.usage": "Send it like this: /plan_time 08:00",
    "plan_time.set": "I'll send your plan every morning at {time}.",
    "plan_time.off": "Morning plans are off. /plan_time 08:00 turns them back on.",
    # approval card and booking results
    "approval.ask": "Shall I call {place} and book a table for {n} on {date} at {time}?",
    "approval.cancel_ask": "Shall I call {place} to cancel your table for {n} on {date} at {time}?",
    "approval.move_ask": "Shall I call {place} to move your table for {n} from {old_date} at {old_time} "
                         "to {date} at {time}?",
    "approval.ask_any": "Shall I call {place} and book {service} on {date} at {time}?",
    "approval.cancel_ask_any": "Shall I call {place} to cancel your booking ({service}) on {date} at {time}?",
    "approval.move_ask_any": "Shall I call {place} to move your booking ({service}) from {old_date} at "
                             "{old_time} to {date} at {time}?",
    "approval.inquire_ask": "Shall I call {place} and ask: {question}?",
    "approval.fallback": "If {time} is full, {fallback} is fine.",
    "approval.note": "I'll also tell them: {note}",
    "approval.book": "Book",
    "approval.dont": "Don't book",
    "approval.call_yes": "Yes, call them",
    "approval.call_no": "Don't call",
    "approval.tap_please": "To be safe, please tap the button to confirm the call.",
    "approval.expired": "This request expired. Ask me again if you still want it.",
    "approval.replaced": "Replaced by a newer request.",
    "approval.cancelled": "Okay, I won't call.",
    "booking.calling": "Calling {place} now. I'll tell you what they say.",
    "booking.confirmed": "Table confirmed by phone: {place}, {n} people, {date} at {time}.",
    "booking.confirmed_any": "Booked by phone: {service} at {place}, {date} at {time}.",
    "booking.confirmed_note": "They said: {note}",
    "booking.reference": "Ref: {ref}",
    "booking.alternative": "{place} can't do {time} but offered {offered_time} on {offered_date}. "
                           "Shall I call back to book it?",
    "booking.call_back": "Yes, call back",
    "booking.no": "No",
    "inquiry.answered": "{place} said: {answer}",
    "inquiry.unclear": "I called {place} but didn't get a clear answer. You can call them: {phone}",
    "booking.declined": "{place} couldn't give a table. You can call them: {phone}",
    "booking.unclear": "I called {place} but couldn't confirm the table. Please call them: {phone}",
    "booking.declined_any": "{place} couldn't take the booking. You can call them: {phone}",
    "booking.unclear_any": "I called {place} but couldn't confirm the booking. Please call them: {phone}",
    "booking.not_reached": "{place} didn't answer. You can call them: {phone}",
    "booking.not_called": "I couldn't call {place} ({reason}). Their number: {phone}",
    "booking.reason.disabled": "calls are off right now",
    "booking.reason.not_allowed": "calls aren't enabled for your account yet",
    "booking.reason.limit": "you've reached today's call limit",
    "booking.reason.busy": "too many calls are running",
    "booking.reason.no_phone": "no phone number is listed",
    "booking.reason.abroad": "I can only call numbers in India",
    "booking.reason.error": "something went wrong on my side",
    "booking.reason.closed_now": "they're closed right now",
    "booking.reason.too_late": "it's too close to the booking time",
    "booking.try_another": "Try another place",
    "booking.cancelled_by_phone": "Cancelled by phone: your table at {place} for {n} on {date} at {time}.",
    "booking.moved_by_phone": "Moved by phone: your table at {place} for {n} is now on {date} at {time}.",
    "booking.cancelled_by_phone_any": "Cancelled by phone: your booking ({service}) at {place} on {date} at "
                                      "{time}.",
    "booking.moved_by_phone_any": "Moved by phone: your booking ({service}) at {place} is now on {date} at "
                                  "{time}.",
    "change.declined": "{place} couldn't make that change, so your booking still stands. "
                       "You can call them: {phone}",
    "change.unclear": "I called {place} but couldn't confirm the change, so I've kept your booking in the "
                      "plan as it was. Please call them to check: {phone}",
    "change.not_reached": "{place} didn't answer, so your booking still stands. You can call them: {phone}",
    "change.not_called": "I couldn't call {place} ({reason}), so your booking still stands. "
                         "Their number: {phone}",
    # day plan
    "plan.header": "Your plan for {date}",
    "plan.booked_line": "Table confirmed by phone",
    "plan.booked_line_any": "Confirmed by phone",
    "plan.empty": "Nothing planned for {date}.",
    "plan.voice_intro": "Here is your plan for {date}.",
    "reminder.soon": "Reminder: this starts in {minutes} minutes.",
    # voice notes
    "voice.empty": "I couldn't hear anything. Please try again.",
    "voice.type_please": "I couldn't process the voice note right now. Please type it.",
    "voice.too_long_now": "That voice note is too long for me right now. "
                          "Please send a shorter one or type it.",
    # photos
    "photo.reading": "Reading your photo…",
    "photo.no_event": "I couldn't find an event date in this photo.",
    "photo.draft": "Add this to your plan? {title}, {date} at {time}",
    "photo.add": "Add to plan",
    "photo.discard": "Discard",
    "photo.added": "Added to your plan.",
    "photo.discarded": "Discarded.",
    # limits, errors, data
    "limit.messages": "You've reached today's message limit. See you tomorrow!",
    "limit.voice": "You've reached today's voice limit. Please type instead.",
    "limit.photos": "You've reached today's photo limit.",
    "limit.dubs": "You've reached today's dubbing limit.",
    # dubbing (Content Studio)
    "dub.working": "Dubbing this into your language. It takes a minute or two…",
    "dub.done": "Here it is in your language.",
    "dub.too_long": "I can dub clips up to {max} seconds. Please send a shorter one.",
    "dub.unsupported": "I can't dub into your language yet. I can dub into English, Hindi, Bengali, "
                       "Gujarati, Kannada, Malayalam, Marathi, Odia, Punjabi, Tamil, Telugu and Assamese.",
    "dub.failed": "Sorry, I couldn't dub this clip.",
    "link.unreadable": "I couldn't see food or a place in that link. Send a screenshot of the reel, or save "
                       "the video and send it here.",
    "error.generic": "Sorry, something went wrong. Please try again in a minute.",
    "service.paused": "The service is paused right now. Please try again later.",
    "forget.confirm": "Delete all your plans, bookings and history?",
    "forget.kept": "Nothing was deleted.",
    "forget.busy": "A call is in progress. Please try again in a few minutes.",
    "forget.done": "All your data has been deleted.",
}


async def t(key: str, lang: str, script: str, **values: object) -> str:
    """The template `key` in this language and script, with values filled in after translation.
    Falls back to English if a translation is unavailable."""
    return _fill(await _template(key, lang, script), values)


def _script(script: str | None) -> str:
    return "Latn" if script == "Latn" else "native"


def _fill(template: str, values: dict) -> str:
    """Like str.format_map, but a missing value leaves its {placeholder} in place instead of raising."""
    return _PLACEHOLDER.sub(lambda m: str(values.get(m.group(1), m.group(0))), template)


async def _template(key: str, lang: str, script: str) -> str:
    english = TEMPLATES[key]
    if not lang or lang == "en-IN":
        return english
    script = _script(script)
    if (cached := await cached_template(key, lang, script)) is not None:
        return cached
    try:
        text = await translate_template(key, lang, script, sarvam.translate)
    except Exception as e:  # noqa: BLE001 - any failure (402 included) means English this time, retried next time
        log.warning("translating %s to %s failed: %s", key, lang, type(e).__name__)
        return english
    await store_template(key, lang, script, text)
    return text


async def cached_template(key: str, lang: str, script: str) -> str | None:
    async with db.session() as s:
        return await s.scalar(
            select(db.Translation.text).where(
                db.Translation.key == key, db.Translation.lang == lang, db.Translation.script == script
            )
        )


Translator = Callable[[str, str, str], Awaitable[str]]


async def translate_template(key: str, lang: str, script: str, translate: Translator) -> str:
    """Translate the whole sentence with each {placeholder} swapped for a token such as <x0>, so word order
    can change (Indian languages put the verb last). If the translation drops or repeats a token, fall back
    to translating only the fragments between placeholders."""
    english = TEMPLATES[key]
    names = _PLACEHOLDER.findall(english)
    if not _LETTER.search(_PLACEHOLDER.sub("", english)):
        return english
    if not names:
        return (await translate(english.strip(), lang, script)).strip()
    tokens = {f"<x{i}>": "{" + name + "}" for i, name in enumerate(names)}
    it = iter(tokens)
    out = (await translate(_PLACEHOLDER.sub(lambda m: next(it), english).strip(), lang, script)).strip()
    # shortcut: token survival through Mayura is unverified on the live API; the check below keeps it safe.
    if all(out.count(tok) == 1 for tok in tokens):
        for tok, ph in tokens.items():
            out = out.replace(tok, ph)
        return out
    log.info("translation of %s to %s lost a placeholder; translating fragments", key, lang)
    return await _translate_fragments(english, lang, script, translate)


async def _translate_fragments(english: str, lang: str, script: str, translate: Translator) -> str:
    """Translate only the plain fragments between {placeholders}; keep each fragment's edge spaces."""
    parts = []
    for part in _PLACEHOLDER_SPLIT.split(english):
        core = part.strip()
        if _PLACEHOLDER.fullmatch(part) or not _LETTER.search(core):
            parts.append(part)
            continue
        lead, trail = part[: len(part) - len(part.lstrip())], part[len(part.rstrip()):]
        parts.append(lead + (await translate(core, lang, script)).strip() + trail)
    return "".join(parts)


async def store_template(key: str, lang: str, script: str, text: str) -> None:
    async with db.session() as s, s.begin():
        await s.execute(
            pg_insert(db.Translation)
            .values(key=key, lang=lang, script=script, text=text)
            .on_conflict_do_nothing()
        )


_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_PLACEHOLDER_SPLIT = re.compile(r"(\{\w+\})")
_LETTER = re.compile(r"[^\W\d_]")

# Weekdays Monday first, then months January first.
_NAMES: dict[str, tuple[list[str], list[str]]] = {
    "en-IN": (
        ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
        ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
         "November", "December"],
    ),
    "hi-IN": (
        ["सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"],
        ["जनवरी", "फ़रवरी", "मार्च", "अप्रैल", "मई", "जून", "जुलाई", "अगस्त", "सितंबर", "अक्टूबर", "नवंबर", "दिसंबर"],
    ),
    "bn-IN": (
        ["সোমবার", "মঙ্গলবার", "বুধবার", "বৃহস্পতিবার", "শুক্রবার", "শনিবার", "রবিবার"],
        ["জানুয়ারি", "ফেব্রুয়ারি", "মার্চ", "এপ্রিল", "মে", "জুন", "জুলাই", "আগস্ট", "সেপ্টেম্বর", "অক্টোবর", "নভেম্বর",
         "ডিসেম্বর"],
    ),
    "gu-IN": (
        ["સોમવાર", "મંગળવાર", "બુધવાર", "ગુરુવાર", "શુક્રવાર", "શનિવાર", "રવિવાર"],
        ["જાન્યુઆરી", "ફેબ્રુઆરી", "માર્ચ", "એપ્રિલ", "મે", "જૂન", "જુલાઈ", "ઑગસ્ટ", "સપ્ટેમ્બર", "ઑક્ટોબર", "નવેમ્બર",
         "ડિસેમ્બર"],
    ),
    "kn-IN": (
        ["ಸೋಮವಾರ", "ಮಂಗಳವಾರ", "ಬುಧವಾರ", "ಗುರುವಾರ", "ಶುಕ್ರವಾರ", "ಶನಿವಾರ", "ಭಾನುವಾರ"],
        ["ಜನವರಿ", "ಫೆಬ್ರವರಿ", "ಮಾರ್ಚ್", "ಏಪ್ರಿಲ್", "ಮೇ", "ಜೂನ್", "ಜುಲೈ", "ಆಗಸ್ಟ್", "ಸೆಪ್ಟೆಂಬರ್", "ಅಕ್ಟೋಬರ್", "ನವೆಂಬರ್",
         "ಡಿಸೆಂಬರ್"],
    ),
    "ml-IN": (
        ["തിങ്കളാഴ്ച", "ചൊവ്വാഴ്ച", "ബുധനാഴ്ച", "വ്യാഴാഴ്ച", "വെള്ളിയാഴ്ച", "ശനിയാഴ്ച", "ഞായറാഴ്ച"],
        ["ജനുവരി", "ഫെബ്രുവരി", "മാർച്ച്", "ഏപ്രിൽ", "മേയ്", "ജൂൺ", "ജൂലൈ", "ഓഗസ്റ്റ്", "സെപ്റ്റംബർ", "ഒക്ടോബർ", "നവംബർ",
         "ഡിസംബർ"],
    ),
    "mr-IN": (
        ["सोमवार", "मंगळवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"],
        ["जानेवारी", "फेब्रुवारी", "मार्च", "एप्रिल", "मे", "जून", "जुलै",
         "ऑगस्ट", "सप्टेंबर", "ऑक्टोबर", "नोव्हेंबर", "डिसेंबर"],
    ),
    "od-IN": (
        ["ସୋମବାର", "ମଙ୍ଗଳବାର", "ବୁଧବାର", "ଗୁରୁବାର", "ଶୁକ୍ରବାର", "ଶନିବାର", "ରବିବାର"],
        ["ଜାନୁଆରୀ", "ଫେବୃଆରୀ", "ମାର୍ଚ୍ଚ", "ଅପ୍ରେଲ", "ମଇ", "ଜୁନ",
         "ଜୁଲାଇ", "ଅଗଷ୍ଟ", "ସେପ୍ଟେମ୍ବର", "ଅକ୍ଟୋବର", "ନଭେମ୍ବର", "ଡିସେମ୍ବର"],
    ),
    "pa-IN": (
        ["ਸੋਮਵਾਰ", "ਮੰਗਲਵਾਰ", "ਬੁੱਧਵਾਰ", "ਵੀਰਵਾਰ", "ਸ਼ੁੱਕਰਵਾਰ", "ਸ਼ਨਿੱਚਰਵਾਰ", "ਐਤਵਾਰ"],
        ["ਜਨਵਰੀ", "ਫ਼ਰਵਰੀ", "ਮਾਰਚ", "ਅਪ੍ਰੈਲ", "ਮਈ", "ਜੂਨ", "ਜੁਲਾਈ", "ਅਗਸਤ", "ਸਤੰਬਰ", "ਅਕਤੂਬਰ", "ਨਵੰਬਰ", "ਦਸੰਬਰ"],
    ),
    "ta-IN": (
        ["திங்கள்", "செவ்வாய்", "புதன்", "வியாழன்", "வெள்ளி", "சனி", "ஞாயிறு"],
        ["ஜனவரி", "பிப்ரவரி", "மார்ச்", "ஏப்ரல்", "மே", "ஜூன்",
         "ஜூலை", "ஆகஸ்ட்", "செப்டம்பர்", "அக்டோபர்", "நவம்பர்", "டிசம்பர்"],
    ),
    "te-IN": (
        ["సోమవారం", "మంగళవారం", "బుధవారం", "గురువారం", "శుక్రవారం", "శనివారం", "ఆదివారం"],
        ["జనవరి", "ఫిబ్రవరి", "మార్చి", "ఏప్రిల్", "మే", "జూన్", "జులై", "ఆగస్టు", "సెప్టెంబర్", "అక్టోబర్", "నవంబర్", "డిసెంబర్"],
    ),
}


def fmt_date(d: date, lang: str) -> str:
    """e.g. "Sunday, 27 December" with the weekday and month in the user's language."""
    # shortcut: native-script names even for Roman-script users (no script argument); add Latn tables if
    # Roman-script users find them hard to read.
    days, months = _NAMES.get(lang, _NAMES["en-IN"])
    return f"{days[d.weekday()]}, {d.day} {months[d.month - 1]}"


def fmt_time(t: dtime, lang: str) -> str:
    """e.g. "17:30" (24-hour digits, understood in every language)."""
    return t.strftime("%H:%M")
