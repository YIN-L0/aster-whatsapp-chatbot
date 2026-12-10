"""Nearby places with prices, found on the web (docs/CARE_HUB.md §2).

One Claude call with the web search server tool finds up to 3 places near the user's area and the price of the
service at each. Code, not the model, decides which prices are shown: a price is kept only when the page it came from
is one the search really returned. Places without a sourced price get the typical range for the area, labelled as an
estimate. Any failure returns None and the caller falls back to the Google Maps link.

Privacy: only the service and the area (ZIP / city / state) are sent – never the user's name, number or health details.
"""

import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import places
from app.config import get_settings
from app.models import PriceLookup, User, utcnow

log = logging.getLogger(__name__)

MAX_PLACES = 3
CACHE_FOR = timedelta(hours=24)
MIN_GAP_SECONDS = 20  # one lookup per user per 20 s
TIMEOUT_SECONDS = 45
MAX_SEARCHES = 4
MAX_RESUMES = 2  # pause_turn: the server's own search loop hit its limit; continue it at most this often

# The basic web search tool (no dynamic filtering): its results come back as web_search_tool_result blocks we can
# read, which the price check below needs. With dynamic filtering the results can stay inside code execution.
WEB_SEARCH_TOOL = "web_search_20250305"

_client = None  # tests put a fake here
_last_lookup: dict[str, float] = {}  # user id -> time of their last lookup (one instance, as the scheduler)

PROMPT = """Find up to {n} real businesses near {area} that offer: {service}.

For each place, find the price of this service and its unit (per unit, per syringe, per session, per visit, per month, \
per bottle, per package…). Look on the place's own website first (price list, menu, booking page), then booking \
sites, directories and review sites. Only give a price you actually saw on a page in your search results, and give \
that page's exact URL as source_url. If you didn't see a price for that place, set "price" to null – never guess a \
place's price.

Then give the typical price range for this service in this area (or the US if the area has too little data), with \
its unit and a short basis, e.g. "3 local price lists" or "national averages".

Prefer places that are open and in or close to {area}. Skip hospitals' emergency departments.

Reply with only this JSON object, no other text:
{{"places": [{{"name": "", "address": "", "phone": "", "website": "", "service": "",
  "price": {{"text": "$12–15", "unit": "per unit", "source_url": ""}} }}],
 "typical_range": {{"low": 0, "high": 0, "unit": "", "basis": ""}}}}
Use "" for anything you don't know. "service" is the short name of what is priced, at most 6 words (e.g. "Initial \
consultation"). "text" is the price as written, without the unit."""


@dataclass
class Place:
    name: str
    address: str = ""
    phone: str = ""
    website: str = ""
    service: str = ""
    price: str = ""  # "$12–15"; empty when no sourced price was found
    unit: str = ""  # "per unit"
    source_url: str = ""


@dataclass
class Result:
    service: str
    area: str
    places: list[Place] = field(default_factory=list)
    typical_low: float | None = None
    typical_high: float | None = None
    typical_unit: str = ""
    typical_basis: str = ""


def enabled() -> bool:
    s = get_settings()
    return s.price_search and s.llm_provider != "openai" and bool(s.anthropic_api_key or _client)


def _client_or_new():
    global _client
    if _client is None:
        import anthropic

        _client = anthropic.AsyncAnthropic(api_key=get_settings().anthropic_api_key or None,
                                           timeout=TIMEOUT_SECONDS, max_retries=1)
    return _client


def _key(service: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", service.lower()).split())[:120]


def _area_key(user: User) -> str:
    return (user.location_zip or f"{user.location_city or ''}|{user.location_state or ''}").lower()[:60]


def norm_url(url: str) -> str:
    """Scheme, www., query, fragment and a trailing slash don't make a different page."""
    try:
        p = urlsplit((url or "").strip())
    except ValueError:
        return ""
    host = (p.hostname or "").lower().removeprefix("www.")
    return f"{host}{p.path.rstrip('/')}" if host else ""


def _get(obj, name: str, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _seen_urls(content: list) -> set[str]:
    """Every page the web search returned in this call, and every page the answer cites."""
    seen = set()
    for block in content:
        kind = _get(block, "type")
        if kind == "web_search_tool_result":
            results = _get(block, "content")
            if isinstance(results, list):  # an error is a single object, not a list
                seen.update(norm_url(_get(r, "url", "")) for r in results)
        elif kind == "text":
            for c in _get(block, "citations") or []:
                seen.add(norm_url(_get(c, "url", "")))
    seen.discard("")
    return seen


def _answer_json(content: list) -> dict | None:
    text = "".join(_get(b, "text", "") for b in content if _get(b, "type") == "text")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _s(v, limit: int) -> str:
    return " ".join(str(v or "").split())[:limit]


def _number(v) -> float | None:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def build_result(data: dict, seen: set[str], service: str, area: str) -> Result:
    """Turns the model's JSON into what is shown. Prices whose page wasn't in the search results are dropped."""
    out = Result(service=service, area=area)
    for raw in data.get("places") or []:
        if not isinstance(raw, dict):
            continue
        place = Place(name=_s(raw.get("name"), 80), address=_s(raw.get("address"), 120), phone=_s(raw.get("phone"), 30),
                      website=_s(raw.get("website"), 200), service=_s(raw.get("service"), 80))
        if not place.name or not (place.address or place.website):
            continue
        if place.website and not place.website.startswith(("http://", "https://")):
            place.website = "https://" + place.website
        price = raw.get("price") if isinstance(raw.get("price"), dict) else {}
        source = _s(price.get("source_url"), 300)
        text = _s(price.get("text"), 100)
        if text and source and norm_url(source) in seen:
            unit = _s(price.get("unit"), 30)
            if "/" in text or " per " in f" {text.lower()}":  # "$11/unit", "$75 per session": the unit is already there
                unit = ""
            place.price, place.unit, place.source_url = text, unit, source
        out.places.append(place)
        if len(out.places) == MAX_PLACES:
            break
    rng = data.get("typical_range") if isinstance(data.get("typical_range"), dict) else {}
    low, high = _number(rng.get("low")), _number(rng.get("high"))
    if low and high and low <= high:
        out.typical_low, out.typical_high = low, high
        out.typical_unit, out.typical_basis = _s(rng.get("unit"), 30), _s(rng.get("basis"), 80)
    return out


async def _search(service: str, user: User) -> tuple[dict | None, set[str]]:
    s = get_settings()
    client = _client_or_new()
    location = {"type": "approximate", "country": "US"}
    if user.location_city:
        location["city"] = user.location_city
    if user.location_state:
        location["region"] = user.location_state
    kwargs = dict(
        model=s.price_search_model or s.anthropic_model,
        max_tokens=4000,
        output_config={"effort": "low"},
        tools=[{"type": WEB_SEARCH_TOOL, "name": "web_search", "max_uses": MAX_SEARCHES, "user_location": location}],
    )
    messages = [{"role": "user", "content": PROMPT.format(n=MAX_PLACES, area=places.label(user), service=service)}]
    content: list = []
    for _ in range(MAX_RESUMES + 1):
        resp = await client.messages.create(**kwargs, messages=messages)
        content += list(resp.content)
        if resp.stop_reason != "pause_turn":
            break
        messages = messages + [{"role": "assistant", "content": resp.content}]  # the server resumes from here
    if resp.stop_reason == "refusal":
        return None, set()
    return _answer_json(content), _seen_urls(content)


async def lookup(db: AsyncSession, user: User, service: str) -> Result | None:
    """Up to 3 places with sourced prices, from the 24 h cache or a new web search. None = not available."""
    service = _s(service, 60)
    area = places.label(user)
    if not (enabled() and service and area):
        return None
    key, area_key = _key(service), _area_key(user)
    cached = await db.scalar(select(PriceLookup).where(
        PriceLookup.query_key == key, PriceLookup.area_key == area_key,
        PriceLookup.created_at > utcnow() - CACHE_FOR).order_by(PriceLookup.created_at.desc()).limit(1))
    if cached:
        r = cached.result
        return Result(**{**r, "places": [Place(**p) for p in r["places"]]})

    uid = str(user.id)
    if time.monotonic() - _last_lookup.get(uid, -MIN_GAP_SECONDS) < MIN_GAP_SECONDS:
        return None
    _last_lookup[uid] = time.monotonic()
    started = time.monotonic()
    try:
        data, seen = await _search(service, user)
    except Exception as e:  # network, rate limit, bad request – the Maps link still works
        log.warning("price search failed: %s", e)
        return None
    if not data:
        log.warning("price search gave no usable answer")
        return None
    result = build_result(data, seen, service, area)
    log.info("price search %r near %s: %d places, %d with a price, %d ms", service, area, len(result.places),
             sum(1 for p in result.places if p.price), int((time.monotonic() - started) * 1000))
    if not result.places:
        return None
    db.add(PriceLookup(query_key=key, area_key=area_key, result=asdict(result)))
    return result


def _money(n: float) -> str:
    return f"${n:,.0f}" if n == int(n) else f"${n:,.2f}"


def _host(url: str) -> str:
    return norm_url(url).split("/")[0]


def typical_line(r: Result) -> str:
    if r.typical_low is None:
        return "No price found online – ask them for a quote"
    span = _money(r.typical_low) if r.typical_low == r.typical_high else f"{_money(r.typical_low)}–{_money(r.typical_high)}"
    return f"No price found – typical in your area: {span}{' ' + r.typical_unit if r.typical_unit else ''} (estimate)"


def message(r: Result, user: User) -> str:
    lines = [f"📍 *{r.service[:1].upper() + r.service[1:]} near {r.area}* – not Aster partners"]
    for i, p in enumerate(r.places, 1):
        contact = " · ".join(x for x in (p.address, p.phone, _host(p.website) if p.website else "") if x)
        if p.price:
            price = f"{p.service or r.service}: *{p.price}{' ' + p.unit if p.unit else ''}* (source: {p.source_url})"
        else:
            price = typical_line(r)
        lines.append(f"\n{i}. *{p.name}*\n{contact}\n{price}")
    lines.append(f"\nMore options: {places.maps_url(r.service, user)}")
    lines.append("\n_Prices come from public websites and may be out of date. Aster hasn't reviewed these places – "
                 "confirm the price, credentials and reviews before you book._")
    return "\n".join(lines)


def for_agent(r: Result) -> list[dict]:
    """What the agent sees, so 'book the second one' can carry on (add_to_calendar)."""
    return [{"n": i, "name": p.name, "address": p.address, "phone": p.phone, "website": p.website,
             "price": f"{p.price} {p.unit}".strip() if p.price else "not found (estimate shown)"}
            for i, p in enumerate(r.places, 1)]
