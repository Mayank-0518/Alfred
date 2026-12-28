from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from types import SimpleNamespace as NS
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import select

from app import db, places
from app.db import Place
from app.ist import IST

CENTRE = (12.9733, 77.6405)  # Indiranagar


def osm(oid, name, *, cuisine=None, phone=None, hours=None, lat=12.9733, lon=77.6405, amenity="restaurant"):
    tags = {"name": name, "amenity": amenity}
    for k, v in (("cuisine", cuisine), ("phone", phone), ("opening_hours", hours)):
        if v:
            tags[k] = v
    return {"type": "node", "id": oid, "lat": lat, "lon": lon, "tags": tags}


@pytest.fixture
def osm_api(monkeypatch):
    seen, elements = [], []

    def handler(req: httpx.Request):
        seen.append(req)
        if "nominatim" in req.url.host:
            return httpx.Response(200, json=[{"lat": str(CENTRE[0]), "lon": str(CENTRE[1])}])
        return httpx.Response(200, json={"elements": elements})

    monkeypatch.setattr(places, "_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(places, "_GEOCODED", {})
    return seen, elements


def fake_decide(monkeypatch, probs=None, fail=False):
    calls = []

    async def decide(state, questions):
        calls.append((state, questions))
        if fail:
            raise RuntimeError("prism down")
        return {"best": {"type": "choice", "choice": max(probs, key=probs.get), "probabilities": probs}}

    monkeypatch.setattr(places.sarvam, "decide", decide)
    return calls


async def test_find_geocodes_searches_ranks_and_upserts(osm_api, monkeypatch):
    seen, elements = osm_api
    elements += [
        osm(1, "Mainland China", cuisine="chinese", phone="080 4112 3456", hours="Mo-Su 12:00-23:00",
            lat=12.9790),
        osm(2, "Chung Wah", cuisine="chinese", hours="Mo-Su 18:00-23:00"),
        osm(3, "Dosa Corner", cuisine="south_indian"),
        {"type": "node", "id": 4, "lat": 1, "lon": 1, "tags": {"amenity": "restaurant"}},  # unnamed: skipped
    ]
    calls = fake_decide(monkeypatch, {"p1": 0.2, "p2": 0.7, "p3": 0.05, "none": 0.05})

    out = await places.find("chinese", "Indiranagar", day=date(2026, 12, 27), at=dtime(17, 0),
                            party_size=2, request_text="meal: chinese")

    assert seen[0].url.params["q"] == "Indiranagar" and seen[0].url.params["countrycodes"] == "in"
    assert seen[0].url.params["featureType"] == "settlement"
    assert seen[0].headers["User-Agent"].startswith("alfred")
    ql = parse_qs(seen[1].content.decode())["data"][0]
    assert 'amenity"~"^(restaurant|fast_food|food_court)$"' in ql and "around:2500,12.9733,77.6405" in ql

    state, q = calls[0]
    assert [c["name"] for c in state["candidates"].values()] == [
        "Mainland China", "Chung Wah", "Dosa Corner"]  # equal matches: the one with a phone number first
    assert set(q["best"]["criteria"]) == {"p1", "p2", "p3", "none"}
    assert out["recommended_place_id"] == "osm:node/2"
    assert out["searched_near"] == "Indiranagar"  # fake Nominatim gives no display_name
    first, second = out["places"][:2]
    assert first["open_at_time"] is False and first["callable"] is True  # dev: test number is dialled
    assert second["why"] == "0.6 km away, chinese, open at 17:00"

    async with db.session() as s:
        rows = {p.place_id: p for p in (await s.execute(select(Place))).scalars()}
    assert set(rows) == {"osm:node/1", "osm:node/2", "osm:node/3"}
    assert rows["osm:node/1"].phone_e164 == "+918041123456"
    assert rows["osm:node/1"].maps_url == "https://www.openstreetmap.org/node/1"


async def test_category_from_request_words(osm_api, monkeypatch):
    seen, elements = osm_api
    elements.append(osm(5, "Looks Salon", amenity=None))
    fake_decide(monkeypatch, {"p1": 0.9, "none": 0.1})
    await places.find("haircut", "HSR Layout", request_text="haircut: barber near home")
    assert 'shop"~"^(hairdresser|beauty|barber)$"' in parse_qs(seen[1].content.decode())["data"][0]


async def test_prism_failure_falls_back_to_open_match_distance(osm_api, monkeypatch):
    _, elements = osm_api
    elements += [
        osm(1, "Far Biryani", cuisine="biryani", hours="Mo-Su 10:00-23:00", lat=12.99),
        osm(2, "Near Biryani", cuisine="biryani", hours="Mo-Su 10:00-23:00"),
        osm(3, "Closed Biryani", cuisine="biryani", hours="Mo-Su 19:00-23:00"),
        osm(4, "Pizza Place", cuisine="pizza", hours="Mo-Su 10:00-23:00"),
    ]
    fake_decide(monkeypatch, fail=True)
    out = await places.find("biryani", "Koramangala", day=date(2026, 12, 27), at=dtime(13, 0))
    assert [p["name"] for p in out["places"]] == ["Near Biryani", "Far Biryani", "Pizza Place"]
    assert out["recommended_place_id"] is None


async def test_unknown_area_and_empty_results(osm_api, monkeypatch):
    calls = fake_decide(monkeypatch, {"none": 1.0})
    assert (await places.find("pizza", "Jayanagar"))["places"] == []
    monkeypatch.setattr(places, "_transport", httpx.MockTransport(lambda r: httpx.Response(200, json=[])))
    places._GEOCODED.clear()
    assert (await places.find("pizza", "Nowhere"))["error"] == "area_not_found"
    assert calls == []


async def test_landmark_falls_back_to_unfiltered_search(monkeypatch):
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        if "nominatim" in req.url.host:
            toll = {"lat": "13.07", "lon": "77.79", "display_name": "Toll"}
            hit = [] if "featureType" in req.url.params else [toll]
            return httpx.Response(200, json=hit)
        return httpx.Response(200, json={"elements": []})

    monkeypatch.setattr(places, "_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(places, "_GEOCODED", {})
    out = await places.find("biryani", "Hoskote toll plaza")
    assert out["searched_near"] == "Toll"
    assert ["featureType" in r.url.params for r in seen[:2]] == [True, False]


async def test_osm_error_raises(monkeypatch):
    monkeypatch.setattr(places, "_transport", httpx.MockTransport(lambda r: httpx.Response(504)))
    monkeypatch.setattr(places, "_GEOCODED", {"jayanagar": (*CENTRE, "Jayanagar")})
    with pytest.raises(httpx.HTTPStatusError):
        await places.find("pizza", "Jayanagar")


async def test_refresh_updates_cached_row(osm_api):
    seen, elements = osm_api
    async with db.session() as s, s.begin():
        s.add(Place(place_id="osm:node/7", name="Old", fetched_at=datetime.now(UTC) - timedelta(hours=3)))
    elements.append(osm(7, "New Name", phone="+91 98450 12345", hours="Mo-Su 11:00-22:00"))
    p = await places.refresh("osm:node/7")
    assert "node(7)" in parse_qs(seen[0].content.decode())["data"][0]
    assert (p.name, p.phone_e164) == ("New Name", "+919845012345")
    assert p.fetched_at > datetime.now(UTC) - timedelta(minutes=1)
    with pytest.raises(ValueError):
        await places.refresh("ChIJgoogle")


@pytest.mark.parametrize("raw,want", [
    ("+91 80 4112 3456", "+918041123456"), ("080-41123456", "+918041123456"), ("9845012345", "+919845012345"),
    ("09845012345; 080 41123456", "+919845012345"), ("919845012345", "+919845012345"),
    ("41123456", None), ("", None), (None, None),
])
def test_e164(raw, want):
    assert places._e164(raw) == want


def at_ist(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=IST)


def hours(spec):
    return Place(place_id="x", name="x", hours={"osm": spec})


def test_opening_hours_basic_days_and_midnight():
    p = hours("Mo-Fr 10:00-22:00; Sa,Su 18:00-02:00")
    assert places.is_open_at(p, at_ist(2026, 12, 28, 9, 59)) is False  # Monday
    assert places.is_open_at(p, at_ist(2026, 12, 28, 10, 0)) is True
    assert places.is_open_at(p, at_ist(2026, 12, 26, 12)) is False  # Saturday noon
    assert places.is_open_at(p, at_ist(2026, 12, 26, 23, 30)) is True
    assert places.is_open_at(p, at_ist(2026, 12, 27, 1, 30)) is True  # Saturday night into Sunday
    assert places.is_open_at(p, at_ist(2026, 12, 29, 1, 30)) is False  # Monday night is not a late day
    assert places.is_open_at(p, datetime(2026, 12, 28, 5, 0, tzinfo=UTC)) is True  # 10:30 IST


def test_opening_hours_split_off_247_wrap_and_unknown():
    lunch_dinner = hours("Mo-Su 12:00-15:00,19:00-23:00; Tu off")
    assert places.is_open_at(lunch_dinner, at_ist(2026, 12, 28, 16)) is False
    assert places.is_open_at(lunch_dinner, at_ist(2026, 12, 28, 20)) is True
    assert places.is_open_at(lunch_dinner, at_ist(2026, 12, 29, 20)) is False  # Tuesday off
    assert places.is_open_at(hours("24/7"), at_ist(2026, 12, 30, 3)) is True
    assert places.is_open_at(hours("Fr-Mo 10:00-12:00"), at_ist(2026, 12, 27, 11)) is True  # Sunday
    assert places.is_open_at(hours("10:00-20:00"), at_ist(2026, 12, 30, 11)) is True
    assert places.is_open_at(hours("Mo-Fr 10:00-18:00; PH off"), at_ist(2026, 12, 30, 11)) is None
    assert places.is_open_at(Place(place_id="x", name="x", hours=None), at_ist(2026, 12, 30, 3)) is None


@pytest.mark.parametrize(
    "request_text, expected",
    [
        ("electronics shop: iphone 16", '"shop"~"^(electronics|mobile_phone|computer|appliance)$"'),
        ("cinema: avatar tonight", '"amenity"~"^(cinema|theatre)$"'),
        ("shop: umbrella", '["name"]["shop"];'),  # an unknown non-food kind: any shop
        ("meal: rooftop chinese", 'amenity"~"^(restaurant|fast_food|food_court)$"'),
    ],
)
async def test_category_from_the_request(osm_api, monkeypatch, request_text, expected):
    seen, _ = osm_api
    await places.find(request_text.partition(": ")[2], "Indiranagar", request_text=request_text)
    assert expected in parse_qs(seen[1].content.decode())["data"][0]


@pytest.mark.parametrize("text, expect", [
    ("meal: andhra hotel biryani", "restaurant"),  # a South Indian "hotel" is a restaurant
    ("stay: lodge near majestic", "tourism"),
])
def test_hotel_means_food_lodge_means_stay(text, expect):
    assert expect in "".join(places._filters(places._words(text)))


async def test_prod_lists_places_with_a_phone_first(osm_api, monkeypatch):
    _, elements = osm_api
    elements += [osm(1, "No Phone Cafe", cuisine="chinese"), osm(2, "Has Phone Cafe", cuisine="chinese",
                                                                 phone="080 4112 3456")]
    fake_decide(monkeypatch, {"p1": 0.1, "p2": 0.8, "none": 0.1})  # Prism prefers the one without a phone
    monkeypatch.setattr(places, "get_settings", lambda: NS(is_prod=True))
    out = await places.find("chinese", "Indiranagar", request_text="meal: chinese")
    assert [(p["name"], p["callable"]) for p in out["places"]] == [("Has Phone Cafe", True),
                                                                   ("No Phone Cafe", False)]
    assert out["recommended_place_id"] is None  # the top place is not Prism's confident pick
