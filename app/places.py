"""Place search, ranking and details from OpenStreetMap (Places package; docs/design.md §6.4).

Free, no key: Nominatim turns the area into coordinates, Overpass finds places around it. OSM has no ratings
or prices and few phone numbers (checked Dec 2026: ~5% of restaurants near Indiranagar list one), so outside
prod the booking gate dials CALL_TEST_NUMBER even for places without a phone.
"""

import logging
import re
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from math import asin, cos, radians, sin, sqrt
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app import db, sarvam
from app.config import get_settings
from app.db import Place
from app.ist import IST, today_ist

log = logging.getLogger(__name__)

NOMINATIM = "https://nominatim.openstreetmap.org/search"
OVERPASS = "https://overpass-api.de/api/interpreter"
# Both services ask for an identifying User-Agent; it names the app, never the user.
HEADERS = {"User-Agent": "alfred-telegram-bot/0.1 (Sarvam hackathon)"}
RADIUS_M = 2500
IST_OFFSET_MIN = 330

# What the user asked for -> OSM tag filters. First match wins (a key longer than 3 letters also matches as a
# word prefix). No match: restaurants for a food (or no) kind, any shop for another kind.
CATEGORIES: list[tuple[tuple[str, ...], list[str]]] = [
    (("spa", "massage"), ['["leisure"="spa"]', '["shop"="massage"]', '["amenity"="spa"]']),
    (
        ("barber", "haircut", "hair", "salon", "parlour", "parlor"),
        ['["shop"~"^(hairdresser|beauty|barber)$"]'],
    ),
    (
        ("cafe", "coffee", "tea", "bakery", "dessert"),
        ['["amenity"~"^(cafe|ice_cream)$"]', '["shop"~"^(bakery|confectionery|pastry)$"]'],
    ),
    (
        ("clinic", "doctor", "hospital", "dentist", "dental"),
        ['["amenity"~"^(clinic|doctors|hospital|dentist)$"]'],
    ),
    (("pharmacy", "chemist", "medical", "medicine"), ['["amenity"="pharmacy"]', '["shop"="chemist"]']),
    (("gym", "fitness", "yoga"), ['["leisure"~"^(fitness_centre|sports_centre)$"]']),
    (("bar", "pub", "brewery", "beer", "drinks"), ['["amenity"~"^(bar|pub|biergarten)$"]']),
    (("cinema", "movie", "movies", "film", "theatre", "theater", "multiplex"),
     ['["amenity"~"^(cinema|theatre)$"]']),
    # Not "hotel": in South India a hotel is usually a restaurant ("Andhra hotel"), so it stays a food search.
    (("lodge", "lodging", "resort", "hostel", "guesthouse", "stay", "room", "rooms"),
     ['["tourism"~"^(hotel|guest_house|hostel|motel)$"]']),
    (
        ("car", "bike", "motorbike", "motorcycle", "scooter", "mechanic", "garage", "tyre", "tire"),
        ['["shop"~"^(car_repair|motorcycle_repair|tyres|car)$"]'],
    ),
    (
        ("electronics", "electronic", "mobile", "phone", "laptop", "computer", "gadget", "tv"),
        ['["shop"~"^(electronics|mobile_phone|computer|appliance)$"]'],
    ),
    (
        ("grocery", "groceries", "supermarket", "kirana", "provisions"),
        ['["shop"~"^(supermarket|convenience|greengrocer)$"]'],
    ),
    (("clothes", "clothing", "apparel", "fashion", "saree", "shoes", "footwear"),
     ['["shop"~"^(clothes|shoes|boutique|fashion)$"]']),
    (("books", "bookshop", "bookstore", "stationery"), ['["shop"~"^(books|stationery)$"]']),
    (("hardware", "tools", "plumbing", "electrical"), ['["shop"~"^(hardware|doityourself|paint)$"]']),
]
FOOD = ['["amenity"~"^(restaurant|fast_food|food_court)$"]']
SHOPS = ['["shop"]']
# Planner kinds that mean "somewhere to eat" (no kind at all also means food, as before).
FOOD_KINDS = {
    "restaurant", "restaurants", "meal", "food", "dinner", "lunch", "breakfast", "brunch", "eat", "eatery",
    "dining", "dhaba", "snacks", "takeaway", "place", "places",
}
STOP = {
    "in",
    "at",
    "near",
    "the",
    "a",
    "for",
    "and",
    "food",
    "restaurant",
    "place",
    "places",
    "khana",
    "best",
}

_transport: httpx.AsyncBaseTransport | None = None  # tests put an httpx.MockTransport here


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=_transport, headers=HEADERS, timeout=30)


async def find(
    query: str,
    area: str,
    *,
    day: date | None = None,
    at: dtime | None = None,
    party_size: int | None = None,
    budget_per_person: int | None = None,
    request_text: str = "",
) -> dict[str, Any]:
    """Geocode the area, find matching places nearby, upsert them, rank with Prism (fallback: open, matches
    the request, distance). Returns {"places": [{"place_id", "name", "rating", "reviews", "price",
    "open_at_time", "callable", "area", "distance_km", "why"}] (best first, at most 3),
    "recommended_place_id": str | None}."""
    geo = await _geocode(area)
    if geo is None:
        return {"places": [], "recommended_place_id": None, "error": "area_not_found"}
    # Same names repeat across India (two Hosakotes near Bengaluru); the planner checks this matches.
    centre, near = geo[:2], geo[2]
    words = _words(f"{request_text} {query}")
    kind = request_text.partition(":")[0] if ":" in request_text else ""
    elements = await _overpass(_search_ql(_filters(words, kind), centre))
    rows = [r for r in (_row(e) for e in elements) if r]
    if not rows:
        return {"places": [], "recommended_place_id": None, "searched_near": near}

    when = _when(day, at)
    cands = [_facts(Place(**r), when, centre, words) for r in rows]
    # shortcut: keep the 6 best lexical matches, nearest first; Prism only ranks those.
    # Places we can phone come first among equal matches: calling them is the point.
    cands.sort(key=lambda c: (-c["match"], not c["has_phone"], c["distance_km"]))
    cands = cands[:6]
    await _upsert([r for r in rows if r["place_id"] in {c["place_id"] for c in cands}])

    recommended = None
    try:
        probs = await _prism_rank(cands, request_text or query, area, day, at, party_size, budget_per_person)
        cands.sort(key=lambda c: (not c["callable"], -probs.get(c["place_id"], 0.0)))
        if probs.get(cands[0]["place_id"], 0.0) >= 0.5:
            recommended = cands[0]["place_id"]
    except Exception:
        log.warning("prism ranking failed; using fallback order", exc_info=True)
        cands.sort(
            key=lambda c: (not c["callable"], c["open_at_time"] is False, -c["match"], c["distance_km"])
        )
    return {"places": [_public(c, at) for c in cands[:3]], "recommended_place_id": recommended,
            "searched_near": near}


async def refresh(place_id: str) -> Place:
    """Re-read one place from Overpass by its OSM ID; updates the cached row and returns it."""
    kind, _, osm_id = place_id.removeprefix("osm:").partition("/")
    if kind not in ("node", "way", "relation") or not osm_id.isdigit():
        raise ValueError(f"not an OSM place id: {place_id}")
    elements = await _overpass(f"[out:json][timeout:25];{kind}({osm_id});out center tags;")
    rows = [r for r in (_row(e) for e in elements) if r]
    if not rows:
        raise LookupError(f"place not found: {place_id}")
    await _upsert(rows[:1])
    async with db.session() as s:
        return (await s.execute(select(Place).where(Place.place_id == rows[0]["place_id"]))).scalar_one()


# --- opening hours -------------------------------------------------------------------------------

DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
_RULE = re.compile(r"^(?:(?P<days>[A-Z][a-z](?:\s*[-,]\s*[A-Z][a-z])*)\s+)?(?P<times>.+)$")
_SPAN = re.compile(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\+?$")


def is_open_at(place: Place, when: datetime) -> bool | None:
    """Whether the place is open at this aware datetime, from its OSM opening_hours; None if unknown or
    written in a form we don't parse (public holidays, months, week numbers...)."""
    spec = place.hours.get("osm") if isinstance(place.hours, dict) else None
    week = _parse_hours(spec) if spec else None
    if week is None:
        return None
    offset = place.utc_offset_min if place.utc_offset_min is not None else IST_OFFSET_MIN
    local = when.astimezone(timezone(timedelta(minutes=offset)))
    minute = local.hour * 60 + local.minute
    today, yesterday = local.weekday(), (local.weekday() - 1) % 7
    for start, end in week[today]:
        if start <= minute < min(end, 1440):
            return True
    # spans past midnight are stored on the day they start
    return any(end > 1440 and minute < end - 1440 for _, end in week[yesterday])


def _parse_hours(spec: str) -> list[list[tuple[int, int]]] | None:
    """OSM opening_hours (common subset) -> for each weekday Mo..Su, a list of (start, end) minutes.
    End may exceed 1440 for spans past midnight. Later rules replace earlier ones for their days."""
    spec = spec.strip()
    if spec == "24/7":
        return [[(0, 1440)] for _ in DAYS]
    week: list[list[tuple[int, int]]] = [[] for _ in DAYS]
    for rule in filter(None, (r.strip() for r in spec.split(";"))):
        m = _RULE.match(rule)
        if not m:
            return None
        days = _days(m["days"]) if m["days"] else list(range(7))
        if days is None:
            return None
        times = m["times"].strip()
        if times in ("off", "closed"):
            spans = []
        elif times == "24/7" or times == "00:00-24:00":
            spans = [(0, 1440)]
        else:
            spans = []
            for part in times.split(","):
                t = _SPAN.match(part.strip())
                if not t:
                    return None
                start, end = int(t[1]) * 60 + int(t[2]), int(t[3]) * 60 + int(t[4])
                spans.append((start, end if end > start else end + 1440))
        for d in days:
            week[d] = spans
    return week


def _days(text: str) -> list[int] | None:
    out: list[int] = []
    for part in text.replace(" ", "").split(","):
        a, _, b = part.partition("-")
        if a not in DAYS or (b and b not in DAYS):
            return None
        i, j = DAYS.index(a), DAYS.index(b or a)
        out += [(i + k) % 7 for k in range((j - i) % 7 + 1)]
    return out


# --- OSM requests --------------------------------------------------------------------------------


_GEOCODED: dict[str, tuple[float, float, str] | None] = {}  # areas barely change; Nominatim asks us to cache


async def _geocode(area: str) -> tuple[float, float, str] | None:
    key = area.strip().lower()
    cache = _GEOCODED
    if key in cache:
        return cache[key]
    params = {"q": area, "format": "json", "limit": 1, "countrycodes": "in"}
    hits = []
    async with _client() as c:
        # Towns and neighbourhoods first: unfiltered, "Hoskote, Bengaluru" matches an apartment block.
        # A street or landmark isn't a settlement, so retry without the filter.
        for extra in ({"featureType": "settlement"}, {}):
            r = await c.get(NOMINATIM, params=params | extra)
            r.raise_for_status()
            if hits := r.json():
                break
    top = hits[0] if hits else None
    cache[key] = (float(top["lat"]), float(top["lon"]), top.get("display_name", area)) if top else None
    return cache[key]


async def _overpass(ql: str) -> list[dict]:
    # shortcut: the public Overpass server can be slow or rate-limit at peaks; self-host or add a mirror
    # if searches start failing.
    async with _client() as c:
        r = await c.post(OVERPASS, data={"data": ql})
    r.raise_for_status()
    return r.json().get("elements", [])


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z]+", text.lower()) if w not in STOP and len(w) > 2]


def _filters(words: list[str], kind: str = "") -> list[str]:
    for keys, filters in CATEGORIES:
        if any(w == k or (len(k) > 3 and w.startswith(k)) for w in words for k in keys):
            return filters
    kind_words = re.findall(r"[a-z]+", kind.lower())
    return FOOD if not kind_words or FOOD_KINDS & set(kind_words) else SHOPS


def _search_ql(filters: list[str], centre: tuple[float, float]) -> str:
    lat, lon = centre
    parts = "".join(f'nwr(around:{RADIUS_M},{lat},{lon})["name"]{f};' for f in filters)
    return f"[out:json][timeout:25];({parts});out center tags 300;"


def _row(e: dict) -> dict[str, Any] | None:
    """Overpass element -> places row. Skips unnamed and disused places."""
    tags = e.get("tags") or {}
    name = tags.get("name:en") or tags.get("name")
    if not name or "disused:amenity" in tags or tags.get("opening_hours") == "closed":
        return None
    lat = e.get("lat") or (e.get("center") or {}).get("lat")
    lon = e.get("lon") or (e.get("center") or {}).get("lon")
    addr = ", ".join(
        tags[k] for k in ("addr:housenumber", "addr:street", "addr:suburb", "addr:city") if tags.get(k)
    )
    return {
        "place_id": f"osm:{e['type']}/{e['id']}",
        "name": name,
        "address": addr or None,
        "phone_e164": _e164(tags.get("contact:phone") or tags.get("phone") or tags.get("contact:mobile")),
        "rating": None,
        "rating_count": None,
        "price_level": None,
        "price_min": None,
        "price_max": None,
        # lat/lon ride along in hours so distance needs no schema change; "osm" is the raw opening_hours.
        "hours": {
            "osm": tags.get("opening_hours"),
            "lat": lat,
            "lon": lon,
            "cuisine": tags.get("cuisine"),
            "kind": tags.get("amenity") or tags.get("shop") or tags.get("leisure") or tags.get("tourism"),
        },
        "utc_offset_min": None,
        "maps_url": f"https://www.openstreetmap.org/{e['type']}/{e['id']}",
    }


def _e164(phone: str | None) -> str | None:
    """First number of an OSM phone tag, as E.164. Indian numbers without +91 are fixed up."""
    if not phone:
        return None
    first = re.split(r"[;/,]", phone)[0].strip()
    digits = re.sub(r"\D", "", first)
    if first.startswith("+"):
        pass
    elif digits.startswith("0") and len(digits) == 11:  # 080 41123456 or 09845012345
        digits = "91" + digits[1:]
    elif len(digits) == 10 and digits[0] in "6789":  # bare mobile
        digits = "91" + digits
    elif not (digits.startswith("91") and len(digits) == 12):
        return None
    return f"+{digits}" if 8 <= len(digits) <= 15 else None


async def _upsert(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    stmt = insert(Place).values(rows)
    cols = {k: stmt.excluded[k] for k in rows[0] if k != "place_id"}
    async with db.session() as s, s.begin():
        await s.execute(
            stmt.on_conflict_do_update(
                index_elements=[Place.place_id], set_={**cols, "fetched_at": func.now()}
            )
        )


# --- ranking -------------------------------------------------------------------------------------


def _when(day: date | None, at: dtime | None) -> datetime | None:
    if at is None:
        return None
    return datetime.combine(day or today_ist(), at, tzinfo=IST)


def _km(a: tuple[float, float], b: tuple[float | None, float | None]) -> float:
    if b[0] is None or b[1] is None:
        return 99.0
    (la1, lo1), (la2, lo2) = map(lambda p: (radians(p[0]), radians(p[1])), (a, b))
    h = sin((la2 - la1) / 2) ** 2 + cos(la1) * cos(la2) * sin((lo2 - lo1) / 2) ** 2
    return round(2 * 6371 * asin(sqrt(h)), 1)


def _facts(p: Place, when: datetime | None, centre: tuple[float, float], words: list[str]) -> dict[str, Any]:
    h = p.hours or {}
    haystack = f"{p.name} {h.get('cuisine') or ''} {h.get('kind') or ''}".lower().replace("_", " ")
    return {
        "place_id": p.place_id,
        "name": p.name,
        "rating": None,
        "reviews": None,
        "price": None,
        "open_at_time": is_open_at(p, when) if when else None,
        "callable": p.phone_e164 is not None or not get_settings().is_prod,
        "has_phone": p.phone_e164 is not None,
        "area": p.address,
        "cuisine": h.get("cuisine"),
        "distance_km": _km(centre, (h.get("lat"), h.get("lon"))),
        "match": sum(w in haystack for w in words),
    }


async def _prism_rank(
    cands: list[dict],
    request: str,
    area: str,
    day: date | None,
    at: dtime | None,
    party_size: int | None,
    budget: int | None,
) -> dict[str, float]:
    """Prism choice over the candidates plus "none" (research MP §2 body b). Returns {place_id: p}."""
    ids = {f"p{i}": c["place_id"] for i, c in enumerate(cands, 1)}
    state = {
        "request": request,
        "area": area,
        "date": day.isoformat() if day else None,
        "time": at.strftime("%H:%M") if at else None,
        "party_size": party_size,
        "budget_per_person_inr": budget,
        "candidates": {
            k: {
                "name": c["name"],
                "cuisine": c["cuisine"],
                "distance_km": c["distance_km"],
                "open_at_requested_time": c["open_at_time"],
                "has_phone": c["has_phone"],
            }
            for k, c in zip(ids, cands, strict=True)
        },
    }
    criteria = {k: f"Candidate {k} fits best" for k in ids} | {"none": "None of them fits the request"}
    questions = {
        "best": {
            "type": "choice",
            "instructions": "Which candidate best fits the request: what they want (cuisine or service), "
            "close to the area, and open at the requested time? Prices and ratings are unknown.",
            "criteria": criteria,
        }
    }
    answers = await sarvam.decide(state, questions)
    probs = answers["best"]["probabilities"]
    return {pid: float(probs.get(k, 0.0)) for k, pid in ids.items()}


def _public(c: dict, at: dtime | None) -> dict[str, Any]:
    why = [f"{c['distance_km']} km away"] if c["distance_km"] < 99 else []
    if c["cuisine"]:
        why.append(c["cuisine"].replace("_", " ").replace(";", ", "))
    if c["open_at_time"] is not None:
        hhmm = at.strftime("%H:%M") if at else ""
        why.append(f"open at {hhmm}" if c["open_at_time"] else f"closed at {hhmm}")
    if not c["callable"]:
        why.append("no phone number, so I can't call to book")
    keys = (
        "place_id",
        "name",
        "rating",
        "reviews",
        "price",
        "open_at_time",
        "callable",
        "area",
        "distance_km",
    )
    return {k: c[k] for k in keys} | {"why": ", ".join(why)}
