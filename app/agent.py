"""Planner sessions and turns on Sarvam Managed Agents (Planner package; docs/design.md §6.2, §6.3).

The Managed Agents client is synchronous, so every blocking SDK call (open a stream and read it to its pause
or end, submit tool results, answer a question, get, create, delete) runs on a dedicated thread pool. Our
tools are async and run on the event loop between rounds: drain in a thread, dispatch here, submit in a
thread.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, time
from functools import partial
from typing import Any

from sarvam_managed_agents import (
    APIConnectionError,
    APIError,
    APITimeoutError,
    ConflictError,
    NotFoundError,
    SarvamManagedAgents,
)
from sarvam_managed_agents.types import FunctionResultBody, ResponseAccepted
from sqlalchemy import and_, or_, select, update

from app import db, telegram, tools
from app.config import get_settings
from app.db import Booking, Event, Place, PlannerSession, User
from app.errors import PermanentError
from app.ist import IST, now_ist, today_ist

log = logging.getLogger("agent")

NS_PLANNER = uuid.UUID("6f1c8f43-5a52-4d0e-9a39-3c1f7d2b8e10")  # fixed forever: message IDs derive from it
MAX_RECONNECTS = 5
MAX_CONFLICTS = 5
TYPING_EVERY = 4.0
CONFLICT_WAIT = 1.0  # seconds before trying again after RESPONSE_STARTING or a busy session
FAILED_STATES = ("declined", "unclear", "not_reached", "not_called")

_client: SarvamManagedAgents | None = None
_pool: ThreadPoolExecutor | None = None


def _sessions() -> Any:
    """`sarvam.agents.sessions` of the one shared client (tests replace this function with a fake)."""
    global _client
    if _client is None:
        _client = SarvamManagedAgents(api_key=get_settings().sarvam_api_key or None)
    return _client.agents.sessions


async def _blocking(fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
    """Run a blocking SDK call on the planner pool; errors retrying can't fix become PermanentError."""
    global _pool
    if _pool is None:
        _pool = ThreadPoolExecutor(get_settings().planner_threads, thread_name_prefix="planner")
    try:
        return await asyncio.get_running_loop().run_in_executor(_pool, partial(fn, *args, **kw))
    except APIError as err:
        if err.status == 402:
            log.error("Sarvam out of credits (402), request_id=%s", err.request_id)
            raise PermanentError("sarvam 402", "service.paused") from err
        if err.status in (400, 401, 403, 422):
            raise PermanentError(f"sarvam {err.status} {err.code}") from err
        raise


def _reason(err: APIError) -> str:
    return (err.reason or "").lower()


# --- reading a stream (runs in the pool) ----------------------------------------------------------


@dataclass
class _Outcome:
    text: str
    kind: str  # "done" | "tools" | "clarify"
    data: dict[str, Any] | None = None


class TurnFailed(Exception):
    """The turn sent an `error` event, or its stream could not be followed. The event is retried, with a
    new message ID if an `error` event ended it (the same ID would replay the failed turn)."""


_OUT_OF_CREDIT = ("balance", "quota", "credit", "402")


def _active(sid: str) -> str | None:
    return _sessions().get(sid).data.active_response_id


def _drain(sid: str, open_stream: Callable[[], Any]) -> _Outcome:
    """Open a stream and read it to its pause or end, reconnecting when it drops."""
    turns = _sessions().turns
    blocks: dict[str, str] = {}
    open_block: str | None = None
    pause: tuple[str, dict[str, Any]] | None = None
    stream = open_stream()
    for _ in range(MAX_RECONNECTS + 1):
        if isinstance(stream, ResponseAccepted):  # the message ID was sent before: replay that turn
            stream = turns.reconnect(sid, active_response_id=stream.response_id)
        elif stream.response_id is None and (stream.duplicate or getattr(stream, "_closed", False)):
            # An empty stream: tool results sent before (duplicate) or a 202 (the turn goes on without us).
            if (rid := _active(sid)) is None:
                return _Outcome("", "done")
            stream = turns.reconnect(sid, active_response_id=rid)
        interrupted = False
        try:
            with stream:
                for ev in stream:
                    kind = ev.get("type")
                    if kind == "text-start":
                        open_block = ev.get("id") or ""
                        blocks[open_block] = ""
                    elif kind == "text-delta":
                        open_block = ev.get("id") or ""
                        blocks[open_block] = blocks.get(open_block, "") + (ev.get("delta") or "")
                        pause = None
                    elif kind == "text-end":
                        open_block = None
                    elif kind in ("tool-output-available", "tool-output-error"):
                        pause = None  # a replay goes past a request that was already answered
                    elif kind == "data-function-call-request":
                        pause = ("tools", ev.get("data") or {})
                    elif kind == "data-clarify-request":
                        pause = ("clarify", ev.get("data") or {})
                    elif kind == "data-stream-interrupted":
                        interrupted = True
                        break
                    elif kind == "error":
                        if any(w in str(ev.get("errorText") or "").lower() for w in _OUT_OF_CREDIT):
                            raise PermanentError("planner out of credit", "service.paused")
                        raise TurnFailed("planner turn failed")
        except (APIConnectionError, APITimeoutError):
            interrupted = True
        if not interrupted:
            text = "\n\n".join(b.strip() for b in blocks.values() if b.strip())
            return _Outcome(text, *pause) if pause else _Outcome(text, "done")
        if open_block is not None:  # the resumed stream restarts this text block from its beginning
            blocks.pop(open_block, None)
            open_block = None
        rid = stream.response_id or _active(sid)
        if rid is None:
            raise TurnFailed("stream dropped and no turn to reconnect to")
        stream = turns.reconnect(sid, active_response_id=rid, last_event_id=stream.last_event_id)
    raise TurnFailed("planner stream kept dropping")


def _submit(sid: str, request_id: str, results: list[FunctionResultBody]) -> _Outcome:
    turns = _sessions().turns
    try:
        return _drain(sid, lambda: turns.submit_tool_results(sid, request_id=request_id, results=results))
    except ConflictError as err:
        if _reason(err) not in ("expired", "already_answered"):
            raise
        # The turn went on without these results; follow whatever is running now.
        if (rid := _active(sid)) is None:
            return _Outcome("", "done")
        return _drain(sid, lambda: turns.reconnect(sid, active_response_id=rid))


# --- following a turn (event loop) ---------------------------------------------------------------


async def _tool_result(user: User, call: dict[str, Any]) -> FunctionResultBody:
    args = call.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = None
    if isinstance(args, dict):
        output, is_error = await tools.dispatch(user, str(call.get("name")), args)
    else:
        output, is_error = json.dumps({"error": "arguments must be a JSON object"}), True
    return FunctionResultBody(tool_call_id=call["toolCallId"], output=output, is_error=is_error)


async def _follow(user: User, row: PlannerSession, first: Callable[[], _Outcome]) -> None:
    """Run `first` in the pool, then tool rounds until the turn ends or asks a question; reply on Telegram."""
    sid = row.sarvam_session_id
    out = await _blocking(first)
    texts = [out.text]
    while out.kind == "tools":
        data = out.data or {}
        results = [await _tool_result(user, c) for c in data.get("calls") or []]
        out = await _blocking(_submit, sid, data["requestId"], results)
        texts.append(out.text)
    text = "\n\n".join(t for t in texts if t)
    questions = [dict(q, answer=None) for q in (out.data or {}).get("questions") or []]
    if out.kind == "clarify" and questions:
        await _set_clarify(row, out.data["requestId"], questions)  # saved before anything is sent
    elif row.clarify_request_id:
        await _set_clarify(row, None, None)
    if text:
        await telegram.send_message(user.tg_chat_id, text)
    if row.clarify_request_id:
        await _send_questions(user, row, questions)


def _choice_value(choice: Any) -> str:
    if isinstance(choice, dict):
        return str(choice.get("value") or choice.get("label") or "")
    return str(choice)


async def _send_questions(user: User, row: PlannerSession, questions: list[dict[str, Any]]) -> None:
    for qi, q in enumerate(questions):
        choices = q.get("choices") or []
        # shortcut: multi_choice is sent as single choice (one tap answers); add toggle buttons and Done if
        # the planner starts asking multi-select questions.
        if q.get("inputType") in ("choice", "multi_choice") and choices:
            buttons = [[(_choice_value(c)[:60], f"cq:{row.id}:{qi}:{ci}")] for ci, c in enumerate(choices)]
            await telegram.send_message(user.tg_chat_id, str(q.get("prompt") or ""), buttons)
        else:
            await telegram.send_message(user.tg_chat_id, str(q.get("prompt") or ""))


async def _set_clarify(row: PlannerSession, request_id: str | None, questions: list | None) -> None:
    async with db.session() as s, s.begin():
        await s.execute(
            update(PlannerSession).where(PlannerSession.id == row.id)
            .values(clarify_request_id=request_id, clarify_questions=questions)
        )
    row.clarify_request_id, row.clarify_questions = request_id, questions


@asynccontextmanager
async def _typing(user: User) -> AsyncIterator[None]:
    async def keep_typing() -> None:
        while True:
            try:
                await telegram.send_chat_action(user.tg_chat_id, "typing")
            except Exception:  # noqa: BLE001 - a missing typing indicator must not fail the turn
                log.debug("typing action failed")
            await asyncio.sleep(TYPING_EVERY)

    task = asyncio.create_task(keep_typing())
    try:
        yield
    finally:
        task.cancel()


# --- sessions --------------------------------------------------------------------------------------


async def _create_remote(user: User) -> tuple[str, int | None]:
    agent_id = get_settings().sarvam_agent_id
    if not agent_id:
        raise PermanentError("SARVAM_AGENT_ID is not set")
    # No end_user_id, ever: sessions with one can't be deleted by /forget.
    session = await _blocking(_sessions().create, agent_id=agent_id, metadata={"u": str(user.id)})
    return session.id, getattr(session.data, "last_agent_version", None)


async def _today_row(user: User, create: bool) -> PlannerSession | None:
    day = today_ist()
    async with db.session() as s:
        row = await s.scalar(
            select(PlannerSession).where(PlannerSession.user_id == user.id, PlannerSession.local_date == day)
        )
    if row is not None or not create:
        return row
    sid, version = await _create_remote(user)
    async with db.session() as s, s.begin():
        row = PlannerSession(user_id=user.id, local_date=day, sarvam_session_id=sid, agent_version=version)
        s.add(row)
        await s.flush()
    return row


async def _replace_session(user: User, row: PlannerSession) -> None:
    """AGENT_VERSION_PINNED: today's row moves to a new Sarvam session."""
    old = row.sarvam_session_id
    sid, version = await _create_remote(user)
    async with db.session() as s, s.begin():
        await s.execute(
            update(PlannerSession).where(PlannerSession.id == row.id).values(
                sarvam_session_id=sid, agent_version=version, clarify_request_id=None, clarify_questions=None
            )
        )
    row.sarvam_session_id, row.agent_version = sid, version
    row.clarify_request_id = row.clarify_questions = None
    try:
        await delete_remote_session(old)
    except Exception:  # noqa: BLE001 - the clock loop's cleanup tries again
        log.warning("could not delete the replaced session")


async def _context_block(user: User) -> str:
    now = now_ist()
    start = datetime.combine(now.date(), time(0), IST)
    async with db.session() as s:
        rows = (await s.execute(
            select(Place.name, Booking.time, Booking.state)
            .join(Place, Place.place_id == Booking.place_id)
            .where(
                Booking.user_id == user.id, Booking.proposed_at >= start, Booking.kind == "book",
                or_(Booking.state.in_(FAILED_STATES),
                    and_(Booking.state == "cancelled", Booking.state_reason == "user_declined")),
            )
            .order_by(Booking.id)
        )).all()
    script = "Latin script" if user.script == "Latn" else "the native script"
    parts = [
        f"now: {now:%a %d %b %Y %H:%M} IST",
        f"user language: {user.lang}, writes in {script}",
        f"home area: {user.area or 'unknown'}",
        f"first name: {user.first_name or 'unknown'}",
    ]
    if rows:
        said = {"cancelled": "user said don't book"}
        parts.append("not booked today: " + "; ".join(
            f"{name} at {t:%H:%M} ({said.get(state, state)})" for name, t, state in rows
        ))
    # Sarvam joins message parts with nothing in between, so end with a blank line before the user's text.
    return "[context] " + " | ".join(parts) + "\n\n"


# --- turns -------------------------------------------------------------------------------------------


async def _finish_pending(user: User, row: PlannerSession) -> None:
    """409 function_call_pending: run and submit the calls an interrupted run left waiting."""
    sid = row.sarvam_session_id
    session = await _blocking(_sessions().get, sid)
    by_request: dict[str, list[dict[str, Any]]] = {}
    for a in session.data.required_actions or []:
        if getattr(a, "type", "function_call") == "function_call":
            by_request.setdefault(a.request_id, []).append(
                {"toolCallId": a.tool_call_id, "name": a.name, "arguments": a.arguments}
            )
    for request_id, calls in by_request.items():
        results = [await _tool_result(user, c) for c in calls]
        await _follow(user, row, partial(_submit, sid, request_id, results))


async def _finish_active(user: User, row: PlannerSession) -> None:
    """Another 409: a turn is running; read it to the end before sending ours."""
    sid = row.sarvam_session_id
    rid = await _blocking(_active, sid)
    if rid is None:
        await asyncio.sleep(CONFLICT_WAIT)
        return
    turns = _sessions().turns
    await _follow(user, row, partial(_drain, sid, partial(turns.reconnect, sid, active_response_id=rid)))


async def _message_id(event_id: int) -> str:
    """Fixed per event, so a retry after a crash or a dropped stream replays the same turn instead of
    running it twice. After a TurnFailed the turn itself failed, and replaying it would fail again, so that
    retry gets a new ID."""
    async with db.session() as s:
        ev = await s.get(Event, event_id)
    seed = f"evt:{event_id}"
    if ev is not None and (ev.last_error or "").startswith("TurnFailed"):
        seed += f":{ev.attempts}"
    return str(uuid.uuid5(NS_PLANNER, seed))


async def _turn(user: User, text: str, event_id: int) -> None:
    row = await _today_row(user, create=True)
    assert row is not None
    message = {
        "id": await _message_id(event_id),
        "role": "user",
        "parts": [{"type": "text", "text": await _context_block(user)}, {"type": "text", "text": text}],
    }
    for _ in range(MAX_CONFLICTS):
        sid = row.sarvam_session_id
        turns = _sessions().turns
        try:
            await _follow(user, row, partial(_drain, sid, partial(turns.stream, id=sid, message=message)))
            return
        except ConflictError as err:
            reason = _reason(err)
            log.info("planner 409 %s, event %s", reason or err.code, event_id)
            if reason == "response_starting":
                await asyncio.sleep(CONFLICT_WAIT)
            elif reason == "function_call_pending":
                await _finish_pending(user, row)
            elif reason == "agent_version_pinned":
                await _replace_session(user, row)
            else:
                await _finish_active(user, row)
        if row.clarify_request_id:  # the recovered turn asked a question: this text answers it
            await _answer_text(user, row, text, event_id)
            return
    raise TurnFailed("planner session stayed busy")


async def _answer(user: User, row: PlannerSession, qi: int, value: str, text: str, event_id: int) -> None:
    """Record an answer to question `qi`; once every question has one, send them all."""
    questions = [dict(q) for q in row.clarify_questions or []]
    if not 0 <= qi < len(questions):
        await _set_clarify(row, None, None)
        await _turn(user, text, event_id)
        return
    questions[qi]["answer"] = value
    if any(q.get("answer") is None for q in questions):
        await _set_clarify(row, row.clarify_request_id, questions)
        return
    answers = {q["id"]: q["answer"] for q in questions}
    sid, request_id = row.sarvam_session_id, row.clarify_request_id
    turns = _sessions().turns
    try:
        await _follow(user, row, partial(
            _drain, sid, partial(turns.answer, sid, request_id=request_id, answers=answers)
        ))
    except (ConflictError, NotFoundError, PermanentError) as err:
        cause = err.__cause__ if isinstance(err, PermanentError) else err
        refused = isinstance(cause, APIError) and cause.status in (400, 422)
        if isinstance(err, PermanentError) and not refused:
            raise  # 402 and auth errors: a fresh turn would fail the same way
        # A refused answer (expired, or 400/422 such as free text for a choice) must not leave the question
        # open, or every later message would be sent as the same refused answer.
        log.info("clarify answer refused, event %s; starting a fresh turn", event_id)
        await _set_clarify(row, None, None)
        await _turn(user, text, event_id)


async def _answer_text(user: User, row: PlannerSession, text: str, event_id: int) -> None:
    questions = row.clarify_questions or []
    qi = next((i for i, q in enumerate(questions) if q.get("answer") is None), 0)
    await _answer(user, row, qi, text, text, event_id)


async def handle_user_text(user: User, text: str, event_id: int) -> None:
    """Answer today's open clarify question with this text, or run a new planner turn and reply."""
    async with _typing(user):
        row = await _today_row(user, create=False)
        if row is not None and row.clarify_request_id:
            await _answer_text(user, row, text, event_id)
        else:
            await _turn(user, text, event_id)


async def answer_choice(
    user: User, planner_session_id: int, question: int, choice: int, event_id: int
) -> None:
    """A tapped clarify button (`cq:` callback data)."""
    async with db.session() as s:
        row = await s.scalar(
            select(PlannerSession)
            .where(PlannerSession.id == planner_session_id, PlannerSession.user_id == user.id)
        )
    if row is None or not row.clarify_request_id:
        log.info("clarify tap with no open question, event %s", event_id)
        return
    questions = row.clarify_questions or []
    choices = (questions[question].get("choices") or []) if 0 <= question < len(questions) else []
    if not 0 <= choice < len(choices):
        log.info("clarify tap out of range, event %s", event_id)
        return
    value = _choice_value(choices[choice])
    async with _typing(user):
        await _answer(user, row, question, value, value, event_id)


async def delete_remote_session(sarvam_session_id: str) -> None:
    """DELETE the Managed Agents session; a 404 is fine."""
    try:
        await _blocking(_sessions().delete, sarvam_session_id)
    except NotFoundError:
        pass
