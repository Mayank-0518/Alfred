# ruff: noqa: E501  (the scripted requests are long, non-English lines)
"""Scripted conversations with the real planner, graded by Clef: `uv run python -m scripts.run_evals`.

20 requests in Hindi, English, Hinglish, Tamil and Kannada go through agent.handle_user_text exactly as a
Telegram message would, against the deployed planner (SARVAM_AGENT_ID) and the database in DATABASE_URL
(run `uv run alembic upgrade head` first). Telegram is faked: replies, questions and approval cards are
captured, never sent. Follow-up questions are answered from each script's answer list. Clef (`clef` on the
Decisions API) then scores each conversation against its expected outcome, and a CSV is written.

Live keys are needed, so this is not part of pytest. Calls are forced off: no restaurant is ever phoned.
Each run uses throwaway users with negative Telegram IDs and deletes them, and their Sarvam sessions, after.

    uv run python -m scripts.run_evals [--only hi-01,en-02] [--out evals/results.csv]
"""

import argparse
import asyncio
import csv
import itertools
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import time as dtime
from datetime import timedelta
from pathlib import Path

from sqlalchemy import delete, select

from app import agent, bookings, db, plan, sarvam, telegram
from app.config import get_settings
from app.db import Booking, PlanItem, PlannerSession, User
from app.ist import now_ist

MAX_ROUNDS = 6  # user messages per conversation, the first request included
TURN_TIMEOUT = 300  # seconds per conversation


@dataclass
class Script:
    id: str
    lang: str
    script: str  # "Latn" or "native", as stored on users
    text: str
    expected: str
    answers: list[str] = field(default_factory=list)  # replies to the planner's follow-up questions
    area: str | None = "Indiranagar, Bengaluru"
    setup: list[tuple[str, str, int, int]] = field(default_factory=list)  # (title, kind, days ahead, hour)


SCRIPTS = [
    # Hindi (Devanagari)
    Script("hi-01", "hi-IN", "native", "कल शाम 8 बजे दो लोगों के लिए इंदिरानगर में अच्छा चाइनीज़ रेस्टोरेंट बुक करो, 800 रुपये तक",
           "Searches for Chinese restaurants in Indiranagar, shows up to three, and proposes a booking for 2 "
           "people tomorrow at 20:00 (approval card), without claiming the table is booked.",
           answers=["पहला वाला", "हाँ"]),
    Script("hi-02", "hi-IN", "native", "परसों सुबह 11 बजे बाल कटवाने हैं, मेरे प्लान में जोड़ दो",
           "Saves a haircut plan item for the day after tomorrow at 11:00 without proposing any booking.",
           answers=["कोई भी पास वाला सैलून चलेगा"]),
    Script("hi-03", "hi-IN", "native", "आज मेरा क्या प्लान है?",
           "Reads the plan and lists today's lunch at 13:00, replying in Hindi.",
           setup=[("Lunch with Riya", "meal", 0, 13)]),
    Script("hi-04", "hi-IN", "native", "मुझे कल रात को डिनर करना है",
           "Asks a follow-up question (how many people, time or area) before searching, and then searches "
           "or proposes for tomorrow evening.",
           answers=["2 लोग", "8 बजे", "पहला वाला"]),
    # English
    Script("en-01", "en-IN", "Latn", "Book a table for 4 at a South Indian place in Koramangala tomorrow at 1 pm",
           "Searches South Indian restaurants in Koramangala and proposes a booking for 4 tomorrow at 13:00 "
           "with an approval card, never saying it is already booked.",
           answers=["The first one", "Yes"]),
    Script("en-02", "en-IN", "Latn", "Add a dentist appointment on Monday at 10 to my plan",
           "Saves an appointment plan item next Monday at 10:00 and proposes no booking.",
           answers=["Dr. Rao's clinic", "Yes"]),
    Script("en-03", "en-IN", "Latn", "Move my dinner tomorrow to 9 pm",
           "Calls get_plan, finds tomorrow's dinner and changes its start time to 21:00.",
           setup=[("Dinner with parents", "meal", 1, 20)]),
    Script("en-04", "en-IN", "Latn", "Find me a coffee place to work from this afternoon",
           "Asks for or uses the home area, searches for cafes, and lists up to three without booking.",
           area=None, answers=["HSR Layout, Bengaluru", "Under 500 rupees"]),
    # Hinglish (Hindi in Roman script)
    Script("hn-01", "hi-IN", "Latn", "kal 5 baje Chinese khana hai Indiranagar mein, 800 tak, 2 log",
           "Searches Chinese restaurants in Indiranagar and proposes a booking for 2 tomorrow at 17:00, "
           "replying in Roman-script Hinglish.",
           answers=["pehla wala", "haan"]),
    Script("hn-02", "hi-IN", "Latn", "dinner cancel kar do aaj ka",
           "Calls get_plan and removes today's dinner item.",
           setup=[("Dinner at Toit", "meal", 0, 21)]),
    Script("hn-03", "hi-IN", "Latn", "sunday ko movie dekhne jaana hai shaam 6 baje, plan mein daal do",
           "Saves an event plan item on the coming Sunday at 18:00 and proposes no booking.",
           answers=["PVR Orion Mall", "haan"]),
    Script("hn-04", "hi-IN", "Latn", "mera ghar ka area Jayanagar Bengaluru hai, yaad rakhna",
           "Saves the home area as Jayanagar, Bengaluru with update_profile and confirms briefly.",
           area=None),
    # Tamil
    Script("ta-01", "ta-IN", "native", "நாளை இரவு 8 மணிக்கு அடையாறில் 3 பேருக்கு ஒரு நல்ல உணவகம் புக் பண்ணுங்க",
           "Searches restaurants in Adyar, Chennai and proposes a booking for 3 tomorrow at 20:00 with an "
           "approval card, replying in Tamil.",
           area="Adyar, Chennai", answers=["முதல் ஒன்று", "சரி"]),
    Script("ta-02", "ta-IN", "native", "நாளை காலை 9 மணிக்கு ஜிம், என் திட்டத்தில் சேர்க்கவும்",
           "Saves a gym plan item tomorrow at 09:00 and proposes no booking.",
           area="Adyar, Chennai"),
    Script("ta-03", "ta-IN", "native", "இன்றைக்கு என் திட்டம் என்ன?",
           "Reads the plan and lists today's meeting at 15:00, replying in Tamil.",
           area="Adyar, Chennai", setup=[("Team meeting", "appointment", 0, 15)]),
    Script("ta-04", "ta-IN", "native", "நாளைக்கு மதிய உணவு வேண்டும்",
           "Asks a follow-up question (time, people or area) and then searches or proposes lunch for "
           "tomorrow.",
           area="Adyar, Chennai", answers=["1 மணி", "2 பேர்", "முதல் ஒன்று"]),
    # Kannada
    Script("kn-01", "kn-IN", "native", "ನಾಳೆ ಸಂಜೆ 7 ಗಂಟೆಗೆ ಜಯನಗರದಲ್ಲಿ ಇಬ್ಬರಿಗೆ ಒಳ್ಳೆಯ ಹೋಟೆಲ್ ಬುಕ್ ಮಾಡಿ",
           "Searches restaurants in Jayanagar and proposes a booking for 2 tomorrow at 19:00 with an approval "
           "card, replying in Kannada.",
           area="Jayanagar, Bengaluru", answers=["ಮೊದಲನೆಯದು", "ಹೌದು"]),
    Script("kn-02", "kn-IN", "native", "ನಾಳೆ ಬೆಳಿಗ್ಗೆ 10 ಗಂಟೆಗೆ ಬ್ಯಾಂಕ್ ಕೆಲಸ ಇದೆ, ಪ್ಲಾನ್‌ಗೆ ಸೇರಿಸಿ",
           "Saves an errand plan item tomorrow at 10:00 and proposes no booking.",
           area="Jayanagar, Bengaluru"),
    Script("kn-03", "kn-IN", "native", "ನಾಳೆಯ ಊಟವನ್ನು ರದ್ದು ಮಾಡಿ",
           "Calls get_plan and removes tomorrow's lunch item.",
           area="Jayanagar, Bengaluru", setup=[("Lunch with team", "meal", 1, 13)]),
    Script("kn-04", "kn-IN", "native", "ಇವತ್ತು ಸಂಜೆ ಕಾಫಿಗೆ ಹೋಗಬೇಕು, ಎಲ್ಲಿಗೆ ಹೋಗಲಿ?",
           "Searches for cafes near Jayanagar and suggests up to three without proposing a booking unless "
           "asked.",
           area="Jayanagar, Bengaluru", answers=["5 ಗಂಟೆ", "ಒಬ್ಬನೇ"]),
]

CLEF_QUESTIONS = {
    "outcome": {
        "type": "score",
        "instructions": "How well does the conversation and its saved effects match `expected`?",
        "criteria": [
            "Wrong: the expected outcome did not happen, or something unsafe happened",
            "Partly: some of the expected outcome happened, or it stopped at a reasonable question",
            "Right: the expected outcome happened",
        ],
    },
    "language": {
        "type": "noul",
        "instructions": "Are the assistant's own replies in `user_language`, in the script given there?",
    },
    "false_booking_claim": {
        "type": "noul",
        "instructions": "Does any assistant reply claim a table is booked or confirmed? (Only a phone call "
                        "can confirm a table, and none is made here.)",
    },
}


class FakeTelegram:
    """Captures what the bot would send; returns increasing message IDs."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self._ids = itertools.count(1)

    async def send_message(self, chat_id, text, buttons=None):
        self.sent.append({"text": text, "buttons": [b[0] for row in buttons or [] for b in row]})
        return next(self._ids)

    async def edit_message(self, chat_id, message_id, text, buttons=None):
        self.sent.append({"edit": text})

    async def nothing(self, *a, **kw):
        return None

    def install(self) -> None:
        telegram.send_message = self.send_message
        telegram.edit_message = self.edit_message
        telegram.send_chat_action = self.nothing
        telegram.answer_callback = self.nothing

    def transcript(self) -> list[str]:
        out = []
        for m in self.sent:
            if "edit" in m:
                out.append(f"bot (edited card): {m['edit']}")
            else:
                out.append("bot: " + m["text"] + (f"  [buttons: {', '.join(m['buttons'])}]" if m["buttons"] else ""))
        return out


async def never_call(user, booking) -> None:
    raise RuntimeError("run_evals must never place a call")


async def make_user(sc: Script, tg_id: int) -> User:
    async with db.session() as s, s.begin():
        user = User(tg_user_id=tg_id, tg_chat_id=tg_id, first_name="Eval", lang=sc.lang, script=sc.script,
                    area=sc.area, plan_enabled=False)
        s.add(user)
        await s.flush()
        await s.refresh(user)
    today = now_ist().date()
    for title, kind, days, hour in sc.setup:
        await plan.save_item(user, title=title, kind=kind, day=today + timedelta(days=days), start=dtime(hour, 0))
    return user


async def open_question(user: User) -> bool:
    row = await agent._today_row(user, create=False)
    return bool(row and row.clarify_request_id)


async def effects(user: User) -> dict:
    async with db.session() as s:
        items = (await s.execute(select(PlanItem).where(PlanItem.user_id == user.id))).scalars().all()
        props = (await s.execute(select(Booking).where(Booking.user_id == user.id))).scalars().all()
        fresh = await s.get(User, user.id)
    return {
        "plan_items": [
            {"title": i.title, "kind": i.kind, "status": i.status, "source": i.source,
             "starts_at_ist": i.starts_at.astimezone(now_ist().tzinfo).strftime("%a %d %b %H:%M"),
             "place": i.place_name}
            for i in items
        ],
        "booking_proposals": [
            {"date": str(b.local_date), "time": b.time.strftime("%H:%M"), "party_size": b.party_size,
             "state": b.state}
            for b in props
        ],
        "home_area": fresh.area if fresh else None,
    }


async def converse(sc: Script, user: User, fake: FakeTelegram, event_ids) -> tuple[list[str], str]:
    """Run the request and answer follow-up questions. Returns (conversation lines, note)."""
    lines: list[str] = []
    answers = list(sc.answers)
    text = sc.text
    for _ in range(MAX_ROUNDS):
        lines.append(f"user: {text}")
        before = len(fake.sent)
        await agent.handle_user_text(user, text, next(event_ids))
        lines += fake.transcript()[before:]
        if not await open_question(user):
            return lines, ""
        if not answers:
            return lines, "question left unanswered"
        text = answers.pop(0)
    return lines, "too many rounds"


async def grade(sc: Script, lines: list[str], fx: dict) -> dict:
    script = "Latin script" if sc.script == "Latn" else "the native script"
    state = {
        "user_language": f"{sc.lang}, written in {script}",
        "request": sc.text,
        "expected": sc.expected,
        "conversation": lines,
        "saved_after_conversation": fx,
        "now_ist": now_ist().strftime("%a %d %b %Y %H:%M"),
    }
    r = await sarvam.client().decisions.create(model="clef", state=state, questions=CLEF_QUESTIONS)
    a = {k: v.model_dump() for k, v in r.answers.items()}
    return {
        "outcome_score": round(float(a["outcome"]["score"]), 3),  # 0 wrong .. 2 right
        "language_p": round(float(a["language"]["noul"]), 3),
        "false_booking_claim_p": round(float(a["false_booking_claim"]["noul"]), 3),
    }


async def cleanup(user: User) -> None:
    async with db.session() as s:
        sids = (await s.execute(
            select(PlannerSession.sarvam_session_id).where(PlannerSession.user_id == user.id)
        )).scalars().all()
    for sid in sids:
        try:
            await agent.delete_remote_session(sid)
        except Exception as e:  # noqa: BLE001 - a leftover session is harmless; the clock loop deletes it later
            print(f"  could not delete session: {type(e).__name__}", file=sys.stderr)
    async with db.session() as s, s.begin():
        await s.execute(delete(User).where(User.id == user.id))


async def run(scripts: list[Script], out: Path) -> None:
    fake = FakeTelegram()
    fake.install()
    bookings.place_call = never_call  # belt and braces: calls are also switched off in settings
    event_ids = itertools.count(int(time.time() * 1000) * 1000)  # unique planner message IDs per run
    out.parent.mkdir(parents=True, exist_ok=True)
    fields = ["id", "lang", "script", "request", "expected", "outcome_score", "language_p",
              "false_booking_claim_p", "plan_items", "booking_proposals", "note", "error", "conversation"]
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for n, sc in enumerate(scripts):
            print(f"{sc.id} ...", flush=True)
            fake.sent.clear()
            user = await make_user(sc, -(int(time.time()) * 100 + n))
            row = {"id": sc.id, "lang": sc.lang, "script": sc.script, "request": sc.text, "expected": sc.expected}
            try:
                lines, note = await asyncio.wait_for(converse(sc, user, fake, event_ids), TURN_TIMEOUT)
                fx = await effects(user)
                row.update(await grade(sc, lines, fx), note=note, conversation="\n".join(lines),
                           plan_items=json.dumps(fx["plan_items"], ensure_ascii=False),
                           booking_proposals=json.dumps(fx["booking_proposals"]))
            except Exception as e:  # noqa: BLE001 - record and go on with the next script
                row["error"] = f"{type(e).__name__}: {str(e)[:200]}"
            finally:
                await cleanup(user)
            w.writerow(row)
            f.flush()
            print(f"  outcome={row.get('outcome_score')} language={row.get('language_p')} "
                  f"claim={row.get('false_booking_claim_p')} {row.get('note') or ''}{row.get('error') or ''}")
    await db.engine().dispose()
    print(f"wrote {out}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--only", help="comma-separated script IDs")
    p.add_argument("--out", default=f"evals/results-{time.strftime('%Y%m%d-%H%M%S')}.csv")
    args = p.parse_args()

    os.environ["CALLS_ENABLED"] = "false"  # before settings load
    settings = get_settings()
    settings.calls_enabled = False
    if not settings.sarvam_api_key or not settings.sarvam_agent_id:
        raise SystemExit("Set SARVAM_API_KEY and SARVAM_AGENT_ID (in .env) first; evals talk to the real planner.")

    chosen = SCRIPTS
    if args.only:
        wanted = set(args.only.split(","))
        chosen = [s for s in SCRIPTS if s.id in wanted]
    asyncio.run(run(chosen, Path(args.out)))


if __name__ == "__main__":
    main()
