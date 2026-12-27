"""Planner tools: validation, ownership, search refs, limits. Places, plan, bookings, Telegram are faked."""

import json
from datetime import date, time, timedelta

import pytest
from sqlalchemy import select, update

from app import bookings, db, i18n, places, plan, telegram, tools
from app.db import Place, Search, User
from app.ist import now_utc
from scripts.deploy_agent import build_spec
from tests.conftest import make_user


@pytest.fixture
async def fakes(monkeypatch):
    calls = []

    async def find(query, area, **kw):
        calls.append(("find", query, area, kw))
        return {"places": [{"place_id": "g1", "name": "Toit", "why": "open"},
                           {"place_id": "g2", "name": "Truffles", "why": "cheap"}],
                "recommended_place_id": "g2"}

    async def propose(user, **kw):
        calls.append(("propose", user.id, kw))
        return {"booking_id": 7, "status": "waiting_for_user_approval"}

    async def remove_item(user, item_id):
        return {"error": plan.BOOKED}

    async def propose_change(user, **kw):
        calls.append(("propose_change", user.id, kw))
        return {"booking_id": 8, "status": "waiting_for_user_approval"}

    async def send_message(chat_id, text, buttons=None):
        calls.append(("send", chat_id, text))
        return 1

    async def t(key, lang, script, **v):
        return f"{key}:{v}"

    monkeypatch.setattr(places, "find", find)
    monkeypatch.setattr(bookings, "propose", propose)
    monkeypatch.setattr(bookings, "propose_change", propose_change)
    monkeypatch.setattr(plan, "remove_item", remove_item)
    monkeypatch.setattr(telegram, "send_message", send_message)
    monkeypatch.setattr(i18n, "t", t)
    async with db.session() as s, s.begin():
        s.add_all([Place(place_id="g1", name="Toit"), Place(place_id="g2", name="Truffles")])
    return calls


async def run(user, name, **args):
    out, is_error = await tools.dispatch(user, name, args)
    return json.loads(out), is_error


async def test_search_returns_refs_and_saves_search(fakes):
    u = await make_user(area="Indiranagar, Bengaluru")
    out, err = await run(u, "search_places", kind="restaurant", query="pizza", time="20:00", party_size=2)
    assert not err
    assert [r["ref"] for r in out["results"]] == ["s1.1", "s1.2"]
    assert "place_id" not in out["results"][0]
    assert out["recommended"] == "s1.2"
    assert fakes[0][2] == "Indiranagar, Bengaluru"  # home area used
    async with db.session() as s:
        assert (await s.get(Search, 1)).place_ids == ["g1", "g2"]


async def test_search_tells_the_planner_where_it_looked(fakes, monkeypatch):
    async def nowhere(query, area, **kw):
        return {"places": [], "recommended_place_id": None, "searched_near": "Hosakote, Harohalli taluk"}

    async def unknown(query, area, **kw):
        return {"places": [], "recommended_place_id": None, "error": "area_not_found"}

    u = await make_user(area="Hosakote, Bengaluru")
    monkeypatch.setattr(places, "find", nowhere)
    out, _ = await run(u, "search_places", kind="restaurant", query="biryani")
    assert out == {"results": [], "searched_near": "Hosakote, Harohalli taluk"}
    monkeypatch.setattr(places, "find", unknown)
    out, _ = await run(u, "search_places", kind="restaurant", query="biryani")
    assert out == {"results": [], "error": "area_not_found"}


async def test_search_needs_an_area(fakes):
    u = await make_user()
    out, err = await run(u, "search_places", kind="cafe", query="coffee")
    assert out == {"error": "need_area"} and err
    assert fakes == []


async def test_search_limit(fakes, monkeypatch):
    monkeypatch.setattr(tools.get_settings(), "limit_searches", 1)
    u = await make_user(area="HSR")
    assert not (await run(u, "search_places", kind="cafe", query="coffee"))[1]
    out, err = await run(u, "search_places", kind="cafe", query="tea")
    assert err and out["error"] == "daily_search_limit_reached"


async def test_propose_resolves_only_own_recent_refs(fakes):
    me, other = await make_user(111, area="HSR"), await make_user(222, area="HSR")
    await run(other, "search_places", kind="restaurant", query="dosa")  # search 1 belongs to other
    args = dict(place_ref="s1.1", date="2026-12-27", time="20:00", party_size=2)
    out, err = await run(me, "propose_booking", **args)
    assert err and out["error"] == "unknown_place_ref"

    await run(me, "search_places", kind="restaurant", query="dosa")  # search 2 is mine
    out, err = await run(me, "propose_booking", **{**args, "place_ref": "s2.2"})
    assert not err and out["booking_id"] == 7
    assert fakes[-1][1] == me.id and fakes[-1][2]["place_id"] == "g2"

    async with db.session() as s, s.begin():
        await s.execute(update(Search).values(created_at=now_utc() - timedelta(hours=25)))
    out, err = await run(me, "propose_booking", **{**args, "place_ref": "s2.2"})
    assert err and out["error"] == "unknown_place_ref"  # older than 24 h


async def test_validation_errors(fakes):
    u = await make_user(area="HSR")
    out, err = await run(u, "propose_booking", place_ref="s1.1", date="2026-12-27", time="20:00",
                         party_size=40)
    assert err and out["error"] == "invalid_arguments"
    out, err = await run(u, "propose_booking", place_ref="x", date="soon", time="20:00", party_size=2)
    assert err and len(out["details"]) == 2
    out, err = await run(u, "save_plan_item", title="Cut", kind="haircut", date="2026-12-27",
                         start_time="10:00", user_id=999)
    assert err  # no extra arguments, and never a user from arguments
    out, err = await run(u, "update_profile")
    assert err
    out, err = await run(u, "launch_rockets")
    assert err and out["error"] == "unknown_tool"


async def test_save_defaults_end_and_resolves_place(fakes, monkeypatch):
    saved = {}

    async def save_item(user, **kw):
        saved.update(kw)
        return {"item_id": 1, "clashes": []}

    monkeypatch.setattr(plan, "save_item", save_item)
    u = await make_user(area="HSR")
    await run(u, "search_places", kind="restaurant", query="dosa")
    out, err = await run(u, "save_plan_item", title="Dinner", kind="meal", date="2026-12-27",
                         start_time="23:00", place_ref="s1.1")
    assert not err
    assert (saved["place_id"], saved["place_name"]) == ("g1", "Toit")
    assert saved["end"].isoformat() == "23:59:00"  # 90 min would cross midnight


async def test_remove_booked_item_points_to_propose_booking_change(fakes):
    u = await make_user()
    out, err = await run(u, "remove_plan_item", item_id=5)
    assert err and "propose_booking_change" in out["error"]
    assert not [c for c in fakes if c[0] == "send"]  # nothing is cancelled or sent silently


async def test_propose_booking_change_args(fakes):
    u = await make_user()
    out, err = await run(
        u, "propose_booking_change", item_id=5, action="move", date="2026-12-28", time="20:00"
    )
    assert not err and out["booking_id"] == 8
    assert fakes[-1] == ("propose_change", u.id, {
        "item_id": 5, "action": "move", "day": date(2026, 12, 28), "at": time(20, 0), "fallback": None,
    })
    for bad in ({"action": "cancel", "time": "20:00"}, {"action": "move"}, {"action": "drop"}):
        out, err = await run(u, "propose_booking_change", item_id=5, **bad)
        assert err and out["error"] == "invalid_arguments"


async def test_update_profile(fakes):
    u = await make_user()
    out, err = await run(u, "update_profile", area="Koramangala, Bengaluru", plan_time="07:30")
    assert not err and out["updated"]["plan_time"] == "07:30:00"
    async with db.session() as s:
        row = (await s.execute(select(User))).scalar_one()
    assert row.area == "Koramangala, Bengaluru" and row.plan_time.hour == 7


async def test_tool_failure_is_a_tool_error(fakes, monkeypatch):
    async def down(*a, **kw):
        raise RuntimeError("google down")

    monkeypatch.setattr(places, "find", down)
    u = await make_user(area="HSR")
    out, err = await run(u, "search_places", kind="cafe", query="coffee")
    assert err and out == {"error": "tool_failed"}


def test_deploy_settings_match_design():
    settings = build_spec()._base_settings()
    functions = settings.pop("functions")
    assert settings == {
        "version": 1, "model": "sarvam-105b", "reasoning": "low", "temperature": 0.4,
        "max_output_tokens": 4000,
        "limits": {"max_turns": 12, "max_tool_calls_per_turn": 20, "max_tokens_per_turn": 200000},
        "builtin_tools": {"web_search": True, "clarify": True, "sandbox": False, "code_mode": False,
                          "todo": False, "schedules": False, "subagents": False},
        "function_timeout_seconds": 300,
    }
    assert [f["name"] for f in functions] == list(tools.TOOLS)
    propose = functions[4]["parameters"]
    assert propose["additionalProperties"] is False
    assert set(propose["required"]) == {"place_ref", "date", "time"}  # party_size: tables only
    ask = functions[list(tools.TOOLS).index("ask_place")]["parameters"]
    assert set(ask["required"]) == {"place_ref", "question"} and ask["additionalProperties"] is False
