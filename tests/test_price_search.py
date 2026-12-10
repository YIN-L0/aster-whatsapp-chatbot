"""Nearby places with prices from a web search (docs/CARE_HUB.md §2). The Claude client is a fake: no network."""

import json
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import func, select

from app import price_search
from app.config import get_settings
from app.db import session_scope
from app.llm import FakeProvider, set_provider
from app.models import PriceLookup
from app.pipeline import handle_inbound
from tests.conftest import inbound
from tests.test_location_calendar import _user, consent, reply

ANSWER = {
    "places": [
        {"name": "Glow Med Spa", "address": "123 Main St, Carmel, IN", "phone": "(317) 555-0100",
         "website": "glowmedspa.example", "service": "Botox",
         "price": {"text": "$12–14", "unit": "per unit", "source_url": "https://www.glowmedspa.example/pricing/"}},
        {"name": "Northside Aesthetics", "address": "45 Range Line Rd, Carmel, IN", "phone": "",
         "website": "https://northside.example", "service": "Botox",
         # a price from a page the search never returned: must not be shown
         "price": {"text": "$9", "unit": "per unit", "source_url": "https://northside.example/made-up"}},
        {"name": "Carmel Skin Studio", "address": "", "phone": "", "website": "https://carmelskin.example",
         "service": "Botox", "price": None},
        {"name": "Fourth Place", "address": "1 Elm St", "website": "", "price": None},
    ],
    "typical_range": {"low": 10, "high": 18, "unit": "per unit", "basis": "3 local price lists"},
}


class FakeClient:
    """Stands in for AsyncAnthropic: one search result block, then the JSON answer."""

    def __init__(self, answer=ANSWER, error: Exception | None = None, pause_first=False):
        self.answer, self.error, self.pause_first, self.calls = answer, error, pause_first, []
        self.messages = self

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        search = NS(type="web_search_tool_result", content=[
            NS(type="web_search_result", url="https://glowmedspa.example/pricing", title="Pricing"),
            NS(type="web_search_result", url="https://northside.example/", title="Home")])
        if self.pause_first and len(self.calls) == 1:
            return NS(stop_reason="pause_turn", content=[NS(type="server_tool_use", id="s1"), search])
        text = self.answer if isinstance(self.answer, str) else "Here you go:\n" + json.dumps(self.answer)
        return NS(stop_reason="end_turn", content=[search, NS(type="text", text=text, citations=None)])


@pytest.fixture
def web(monkeypatch):
    monkeypatch.setattr(get_settings(), "price_search", True)
    monkeypatch.setattr(get_settings(), "llm_provider", "anthropic")
    monkeypatch.setattr(price_search, "_last_lookup", {})
    client = FakeClient()
    monkeypatch.setattr(price_search, "_client", client)
    return client


async def located_user(channel):
    await consent(channel)
    set_provider(FakeProvider([[{"name": "set_location", "input": {"zip": "46032", "city": "Carmel", "state": "IN"}}],
                               reply("Saved.")]))
    await handle_inbound(inbound("46032 Carmel IN"))


async def ask_botox(channel):
    fake = FakeProvider([[{"name": "search_nearby", "input": {"query": "Botox"}}], reply("Here are a few nearby 👇")])
    set_provider(fake)
    await handle_inbound(inbound("How much is botox near me?"))
    return fake


async def test_cards_show_sourced_prices_and_an_estimate_where_none_was_found(channel, web):
    await located_user(channel)
    fake = await ask_botox(channel)
    text = channel.sent[-1]["text"]
    assert text.startswith("📍 *Botox near Carmel, IN 46032* – not Aster partners")
    assert "1. *Glow Med Spa*" in text and "Botox: *$12–14 per unit* (source: https://www.glowmedspa.example/pricing/)" in text
    assert "123 Main St, Carmel, IN · (317) 555-0100 · glowmedspa.example" in text
    # the unsourced $9 is dropped: that place gets the labelled estimate instead
    assert "$9" not in text
    assert text.count("No price found – typical in your area: $10–$18 per unit (estimate)") == 2
    assert "3. *Carmel Skin Studio*" in text and "Fourth Place" not in text  # max 3
    assert "google.com/maps/search/?api=1&query=Botox+near+Carmel" in text
    assert "confirm the price" in text
    # only the area went to the search, and the agent got the places for follow-ups
    call = web.calls[0]
    assert call["tools"][0]["type"] == "web_search_20250305"
    assert call["tools"][0]["user_location"] == {"type": "approximate", "country": "US", "city": "Carmel", "region": "IN"}
    assert "Emily" not in json.dumps(call["messages"]) and "15551230000" not in json.dumps(call["messages"])
    tool_result = json.dumps([m.get("content") for m in fake.calls[-1].messages], default=str)
    assert "Glow Med Spa" in tool_result and "not found (estimate shown)" in tool_result


async def test_same_search_is_cached_for_a_day(channel, web):
    await located_user(channel)
    await ask_botox(channel)
    await ask_botox(channel)
    assert len(web.calls) == 1
    assert "Glow Med Spa" in channel.sent[-1]["text"]
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(PriceLookup)) == 1


@pytest.mark.parametrize("client", [FakeClient(error=RuntimeError("overloaded")), FakeClient(answer="Sorry, no JSON"),
                                    FakeClient(answer={"places": [{"name": "No address or website"}]})])
async def test_failures_fall_back_to_the_maps_link(channel, web, monkeypatch, client):
    monkeypatch.setattr(price_search, "_client", client)
    await located_user(channel)
    await ask_botox(channel)
    text = channel.sent[-1]["text"]
    assert "Other options near Carmel, IN 46032" in text and "google.com/maps/search" in text


async def test_paused_search_is_resumed(channel, web, monkeypatch):
    client = FakeClient(pause_first=True)
    monkeypatch.setattr(price_search, "_client", client)
    await located_user(channel)
    await ask_botox(channel)
    assert len(client.calls) == 2 and client.calls[1]["messages"][-1]["role"] == "assistant"
    assert "Glow Med Spa" in channel.sent[-1]["text"]


async def test_switched_off_or_openai_gives_the_link_only(channel, web, monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_provider", "openai")
    await located_user(channel)
    await ask_botox(channel)
    assert web.calls == [] and "Other options near" in channel.sent[-1]["text"]


async def test_no_location_still_asks_first(channel, web):
    await consent(channel)
    await ask_botox(channel)
    assert channel.sent[-1]["type"] == "location_request" and web.calls == []


def test_url_matching_ignores_scheme_www_and_trailing_slash():
    assert price_search.norm_url("https://www.A.example/p/") == price_search.norm_url("http://a.example/p")
    assert price_search.norm_url("https://a.example/p?x=1#y") == "a.example/p"
    assert price_search.norm_url("not a url") == ""


def test_no_typical_range_says_ask_for_a_quote():
    r = price_search.build_result({"places": [{"name": "A", "address": "1 St"}]}, set(), "Facial", "Carmel, IN")
    assert price_search.typical_line(r) == "No price found online – ask them for a quote"
