"""Planner turns against a fake Managed Agents SDK (same method names and arguments as sarvam_managed_agents
0.2.0). Telegram, i18n and the tools are faked; the database is real."""

import uuid
from collections import deque
from types import SimpleNamespace

import pytest
from sarvam_managed_agents import ConflictError, NotFoundError
from sarvam_managed_agents.types import ResponseAccepted
from sqlalchemy import select

from app import agent, db, telegram, tools
from app.db import PlannerSession
from tests.conftest import make_user


class FakeStream:
    def __init__(self, events, response_id="resp1", duplicate=False):
        self.events, self.response_id, self.duplicate = events, response_id, duplicate
        self.last_event_id = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def __iter__(self):
        for i, ev in enumerate(self.events, 1):
            self.last_event_id = str(i)
            yield ev


def text(*chunks, block="t1"):
    deltas = [{"type": "text-delta", "id": block, "delta": c} for c in chunks]
    return [{"type": "text-start", "id": block}, *deltas, {"type": "text-end", "id": block}]


TOOL_CALL = {"type": "data-function-call-request", "data": {
    "requestId": "req1", "calls": [{"toolCallId": "c1", "name": "get_plan",
                                    "arguments": {"from_date": "2026-12-27", "to_date": "2026-12-27"}}]}}
CLARIFY = {"type": "data-clarify-request", "data": {"requestId": "clr1", "questions": [
    {"id": "q_party", "prompt": "How many people?", "inputType": "choice", "choices": ["1", "2", "3"]}]}}


class FakeTurns:
    def __init__(self, log):
        self.log, self.queue = log, {}

    def push(self, method, *results):
        self.queue.setdefault(method, deque()).extend(results)

    def _next(self, method, *args, **kw):
        self.log.append((method, args, kw))
        result = self.queue[method].popleft()
        if isinstance(result, Exception):
            raise result
        return result

    def stream(self, *, id, message):
        return self._next("stream", id=id, message=message)

    def submit_tool_results(self, conversation_id, /, *, request_id, results):
        return self._next("submit", conversation_id, request_id=request_id, results=results)

    def answer(self, conversation_id, /, *, request_id, answers):
        return self._next("answer", conversation_id, request_id=request_id, answers=answers)

    def reconnect(self, conversation_id, /, *, active_response_id, last_event_id=None):
        return self._next("reconnect", conversation_id, active_response_id=active_response_id,
                          last_event_id=last_event_id)


class FakeSessions:
    def __init__(self):
        self.log = []
        self.turns = FakeTurns(self.log)
        self.required_actions = []
        self.active_response_id = None
        self.n = 0

    def create(self, *, agent_id, metadata):
        self.n += 1
        self.log.append(("create", (), {"agent_id": agent_id, "metadata": metadata}))
        return SimpleNamespace(id=f"conv{self.n}", data=SimpleNamespace(last_agent_version=3))

    def get(self, sid):
        self.log.append(("get", (sid,), {}))
        return SimpleNamespace(data=SimpleNamespace(
            required_actions=self.required_actions, active_response_id=self.active_response_id))

    def delete(self, sid):
        self.log.append(("delete", (sid,), {}))
        if sid == "gone":
            raise NotFoundError("not found", status=404)


def conflict(reason):
    return ConflictError("conflict", status=409, code="CHAT_CONFLICT", reason=reason)


@pytest.fixture
def sdk(monkeypatch):
    fake = FakeSessions()
    sent, dispatched = [], []

    async def send_message(chat_id, text, buttons=None):
        async with db.session() as s:  # what the row held when this message went out
            row = await s.scalar(select(PlannerSession))
        sent.append((text, buttons, row.clarify_request_id if row else None))
        return len(sent)

    async def chat_action(chat_id, action):
        pass

    async def dispatch(user, name, args):
        dispatched.append((user.id, name, args))
        return '{"items": []}', False

    monkeypatch.setattr(agent, "_sessions", lambda: fake)
    monkeypatch.setattr(agent.get_settings(), "sarvam_agent_id", "agent_1")
    monkeypatch.setattr(telegram, "send_message", send_message)
    monkeypatch.setattr(telegram, "send_chat_action", chat_action)
    monkeypatch.setattr(tools, "dispatch", dispatch)
    fake.sent, fake.dispatched = sent, dispatched
    return fake


def methods(fake):
    return [m for m, _, _ in fake.log]


async def row_of(user):
    async with db.session() as s:
        return await s.scalar(select(PlannerSession).where(PlannerSession.user_id == user.id))


async def test_tool_round_then_reply(sdk):
    u = await make_user(area="HSR, Bengaluru")
    sdk.turns.push("stream", FakeStream([*text("Let me check. "), TOOL_CALL]))
    sdk.turns.push("submit", FakeStream(text("You're free tomorrow.", block="t2")))
    await agent.handle_user_text(u, "kal kya plan hai?", 42)

    assert methods(sdk) == ["create", "stream", "submit"]
    assert sdk.log[0][2] == {"agent_id": "agent_1", "metadata": {"u": str(u.id)}}  # no end_user_id
    message = sdk.log[1][2]["message"]
    assert message["id"] == str(uuid.uuid5(agent.NS_PLANNER, "evt:42"))
    assert message["parts"][0]["text"].startswith("[context] now: ")
    assert "home area: HSR, Bengaluru" in message["parts"][0]["text"]
    assert message["parts"][1]["text"] == "kal kya plan hai?"
    assert sdk.dispatched == [(u.id, "get_plan", {"from_date": "2026-12-27", "to_date": "2026-12-27"})]
    result = sdk.log[2][2]["results"][0]
    assert (sdk.log[2][2]["request_id"], result.tool_call_id, result.is_error) == ("req1", "c1", False)
    assert [s[0] for s in sdk.sent] == ["Let me check.\n\nYou're free tomorrow."]
    row = await row_of(u)
    assert (row.sarvam_session_id, row.agent_version) == ("conv1", 3)

    # a second message the same day reuses the session
    sdk.turns.push("stream", FakeStream(text("ok")))
    await agent.handle_user_text(u, "thanks", 43)
    assert methods(sdk).count("create") == 1


async def test_clarify_round_and_choice_answer(sdk):
    u = await make_user()
    sdk.turns.push("stream", FakeStream([*text("Sure."), CLARIFY]))
    await agent.handle_user_text(u, "dinner tonight", 1)

    row = await row_of(u)
    assert row.clarify_request_id == "clr1"
    question = sdk.sent[1]
    assert question[0] == "How many people?"
    assert question[1] == [[(c, f"cq:{row.id}:0:{i}")] for i, c in enumerate(["1", "2", "3"])]
    assert all(s[2] == "clr1" for s in sdk.sent)  # saved before anything was sent

    other = await make_user(222)
    await agent.answer_choice(other, row.id, 0, 1, 2)  # someone else's session: ignored
    await agent.answer_choice(u, row.id, 0, 9, 2)  # no such choice: ignored
    assert "answer" not in methods(sdk)

    sdk.turns.push("answer", FakeStream(text("Booking for 2, looking now.")))
    await agent.answer_choice(u, row.id, 0, 1, 3)
    assert sdk.log[-1][2] == {"request_id": "clr1", "answers": {"q_party": "2"}}
    assert sdk.sent[-1][0] == "Booking for 2, looking now."
    assert (await row_of(u)).clarify_request_id is None

    await agent.answer_choice(u, row.id, 0, 1, 4)  # a second tap: nothing open any more
    assert methods(sdk).count("answer") == 1


async def test_typed_text_answers_open_question(sdk):
    u = await make_user()
    sdk.turns.push("stream", FakeStream([CLARIFY]))
    await agent.handle_user_text(u, "dinner", 1)
    sdk.turns.push("answer", FakeStream(text("Got it.")))
    await agent.handle_user_text(u, "we are 4", 2)
    assert sdk.log[-1][0] == "answer" and sdk.log[-1][2]["answers"] == {"q_party": "we are 4"}


async def test_expired_question_runs_a_fresh_turn(sdk):
    u = await make_user()
    sdk.turns.push("stream", FakeStream([CLARIFY]), FakeStream(text("Fresh reply")))
    await agent.handle_user_text(u, "dinner", 1)
    sdk.turns.push("answer", NotFoundError("gone", status=404))
    await agent.handle_user_text(u, "4 people", 2)
    assert methods(sdk)[-2:] == ["answer", "stream"]
    assert sdk.log[-1][2]["message"]["parts"][1]["text"] == "4 people"
    assert sdk.sent[-1][0] == "Fresh reply"
    assert (await row_of(u)).clarify_request_id is None


async def test_function_call_pending_is_recovered_then_message_sent(sdk):
    u = await make_user()
    sdk.required_actions = [SimpleNamespace(type="function_call", request_id="old", tool_call_id="c9",
                                            name="get_plan", arguments={"from_date": "2026-12-26",
                                                                        "to_date": "2026-12-26"})]
    sdk.turns.push("stream", conflict("function_call_pending"), FakeStream(text("New answer")))
    sdk.turns.push("submit", FakeStream(text("Old answer")))
    await agent.handle_user_text(u, "and tomorrow?", 5)

    assert methods(sdk) == ["create", "stream", "get", "submit", "stream"]
    assert sdk.log[3][2]["request_id"] == "old" and sdk.log[3][2]["results"][0].tool_call_id == "c9"
    assert sdk.log[1][2]["message"]["id"] == sdk.log[4][2]["message"]["id"]
    assert [s[0] for s in sdk.sent] == ["Old answer", "New answer"]


async def test_running_turn_and_starting_conflicts(sdk, monkeypatch):
    monkeypatch.setattr(agent, "CONFLICT_WAIT", 0)
    u = await make_user()
    sdk.active_response_id = "busy"
    sdk.turns.push("stream", conflict("RESPONSE_STARTING"), conflict(None), FakeStream(text("Done")))
    sdk.turns.push("reconnect", FakeStream(text("Earlier reply")))
    await agent.handle_user_text(u, "hi", 6)
    assert methods(sdk) == ["create", "stream", "stream", "get", "reconnect", "stream"]
    assert sdk.log[4][2]["active_response_id"] == "busy"
    assert [s[0] for s in sdk.sent] == ["Earlier reply", "Done"]


async def test_version_pinned_moves_to_a_new_session(sdk):
    u = await make_user()
    sdk.turns.push("stream", conflict("AGENT_VERSION_PINNED"), FakeStream(text("Hi")))
    await agent.handle_user_text(u, "hi", 7)
    assert sdk.log[-1][2]["id"] == "conv2"
    assert ("delete", ("conv1",), {}) in sdk.log
    assert (await row_of(u)).sarvam_session_id == "conv2"


async def test_interrupted_stream_reconnects_and_drops_partial_block(sdk):
    u = await make_user()
    sdk.turns.push("stream", FakeStream([{"type": "text-start", "id": "t1"},
                                         {"type": "text-delta", "id": "t1", "delta": "Hel"},
                                         {"type": "data-stream-interrupted", "data": {"reason": "x"}}]))
    sdk.turns.push("reconnect", FakeStream(text("Hello there")))
    await agent.handle_user_text(u, "hi", 8)
    assert sdk.log[-1][2] == {"active_response_id": "resp1", "last_event_id": "3"}
    assert [s[0] for s in sdk.sent] == ["Hello there"]


async def test_duplicate_message_replays_the_turn(sdk):
    u = await make_user()
    accepted = ResponseAccepted(conversationId="conv1", responseId="r0", duplicate=True)
    # the replay passes an already answered tool request, so no tool runs again
    sdk.turns.push("stream", accepted)
    sdk.turns.push("reconnect", FakeStream([TOOL_CALL, {"type": "tool-output-available", "toolCallId": "c1"},
                                            *text("Replayed")]))
    await agent.handle_user_text(u, "hi", 9)
    assert sdk.log[-1][2] == {"active_response_id": "r0", "last_event_id": None}
    assert sdk.dispatched == []
    assert [s[0] for s in sdk.sent] == ["Replayed"]


async def test_error_event_raises_for_retry(sdk):
    u = await make_user()
    sdk.turns.push("stream", FakeStream([{"type": "error", "errorText": "boom"}]))
    with pytest.raises(agent.TurnFailed):
        await agent.handle_user_text(u, "hi", 10)
    assert sdk.sent == []


async def test_submit_expired_follows_the_running_turn(sdk):
    u = await make_user()
    sdk.active_response_id = "r5"
    sdk.turns.push("stream", FakeStream([TOOL_CALL]))
    sdk.turns.push("submit", conflict("expired"))
    sdk.turns.push("reconnect", FakeStream(text("Carried on")))
    await agent.handle_user_text(u, "hi", 11)
    assert [s[0] for s in sdk.sent] == ["Carried on"]


async def test_delete_remote_session_ignores_404(sdk):
    await agent.delete_remote_session("gone")
    await agent.delete_remote_session("conv1")
    assert methods(sdk) == ["delete", "delete"]
