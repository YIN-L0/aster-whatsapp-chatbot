"""My Care Hub web page: private links, the summary API and its changes (H3, docs/CARE_HUB.md §3.3–3.5)."""

from datetime import timedelta
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import care_hub, hub
from app.config import get_settings
from app.db import session_scope
from app.llm import FakeProvider, set_provider
from app.main import app
from app.models import Appointment, Checkin, HubToken, User, UserProduct, utcnow
from app.pipeline import handle_inbound
from tests.conftest import inbound
from tests.test_location_calendar import consent


@pytest.fixture
def web():
    hub._calls.clear()
    with TestClient(app) as client:
        yield client


async def _user() -> User:
    async with session_scope() as db:
        return await db.scalar(select(User))


async def _link(channel) -> str:
    set_provider(FakeProvider([]))  # no LLM: buttons only
    await handle_inbound(inbound("Open My Care Hub", button_id="care:web"))
    text = channel.sent[-1]["text"]
    return text.split("/hub#t=")[1].split()[0]


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


async def _seed(user):
    async with session_scope() as db:
        db.add_all([
            Appointment(user_id=user.id, starts_at=utcnow() + timedelta(days=8), purpose="other",
                        source="user_reported", provider_slug="external", provider_name="Glow Med Spa",
                        service="Botox Treatment", location="123 Park Avenue, New York, NY",
                        website="https://glow.example"),
            Appointment(user_id=user.id, starts_at=utcnow() + timedelta(days=12), purpose="consultation",
                        provider_name="Claire Benson", service="consultation"),
            UserProduct(user_id=user.id, name="Vitamin C", servings_total=30,
                        received_on=care_hub.today(user) - timedelta(days=22)),
        ])


async def test_link_from_whatsapp_opens_the_summary(channel, web):
    await consent(channel)
    user = await _user()
    await _seed(user)
    token = await _link(channel)
    text = channel.sent[-1]["text"]
    assert "🌿 *My Care Hub* – 2 upcoming visits · 1 product · 0 devices" in text and "don't forward it" in text
    async with session_scope() as db:
        row = await db.scalar(select(HubToken))
        assert row.token_hash != token and len(row.token_hash) == 64  # only the hash is stored

    page = web.get("/hub")
    assert page.status_code == 200 and "My Care Hub" in page.text
    assert page.headers["cache-control"] == "no-store" and page.headers["referrer-policy"] == "no-referrer"

    r = web.get("/hub/api/summary", headers=_auth(token))
    assert r.status_code == 200
    data = r.json()
    assert data["tiles"] == {"visits": 2, "products": 1, "devices": 0}
    own, clinic = data["services"]
    assert (own["service"], own["provider"], own["kind"], own["own"]) == ("Botox Treatment", "Glow Med Spa",
                                                                          "Your provider", True)
    assert own["location"] == "123 Park Avenue, New York, NY" and own["website"] == "https://glow.example"
    assert own["calendar"]["ics"].endswith(".ics") and "calendar.google.com" in own["calendar"]["google"]
    assert own["requests"]["reschedule"]["text"].startswith("I'd like to reschedule my Botox Treatment on ")
    assert (clinic["provider"], clinic["with"], clinic["own"]) == ("Essence Aesthetics & Wellness", "Claire Benson", False)
    [p] = data["products"]
    assert (p["days_left"], p["servings_left"], p["badge"], p["days_total"]) == (8, 8, "Reorder soon", 30)
    assert r.headers["cache-control"] == "no-store"


async def test_reschedule_opens_whatsapp_when_the_number_is_set(channel, web, monkeypatch):
    monkeypatch.setattr(get_settings(), "whatsapp_display_number", "+1 (317) 555-0199")
    await consent(channel)
    await _seed(await _user())
    token = await _link(channel)
    link = web.get("/hub/api/summary", headers=_auth(token)).json()["services"][0]["requests"]["cancel"]["link"]
    assert link.startswith("https://wa.me/13175550199?text=")
    assert unquote(link.split("text=")[1]).startswith("I'd like to cancel my Botox Treatment on ")


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": "Bearer " + "x" * 200}])
async def test_bad_tokens_are_refused(channel, web, headers):
    assert web.get("/hub/api/summary", headers=headers).status_code == 401


async def test_new_link_revokes_the_old_one_and_sign_out_revokes_all(channel, web):
    await consent(channel)
    first = await _link(channel)
    second = await _link(channel)
    assert web.get("/hub/api/summary", headers=_auth(first)).status_code == 401
    assert web.get("/hub/api/summary", headers=_auth(second)).status_code == 200

    await handle_inbound(inbound("Privacy", button_id="menu:privacy"))
    assert "care:signout" in [b["id"] for b in channel.sent[-1]["buttons"]]
    await handle_inbound(inbound("Sign out of Hub", button_id="care:signout"))
    assert "no longer work" in channel.sent[-1]["text"]
    assert web.get("/hub/api/summary", headers=_auth(second)).status_code == 401


async def test_expired_link_is_refused(channel, web):
    await consent(channel)
    token = await _link(channel)
    async with session_scope() as db:
        row = await db.scalar(select(HubToken))
        row.expires_at = utcnow() - timedelta(minutes=1)
    assert web.get("/hub/api/summary", headers=_auth(token)).json()["detail"] == "expired"


async def test_products_and_devices_change_from_the_page(channel, web):
    await consent(channel)
    user = await _user()
    token = await _link(channel)
    h = _auth(token)
    r = web.post("/hub/api/products", headers=h, json={"name": "Probiotic Supplement", "servings_total": 30,
                                                       "received_on": str(care_hub.today(user) - timedelta(days=8))})
    assert r.status_code == 200 and r.json()["days_left"] == 22 and r.json()["badge"] == "On track"
    pid = r.json()["id"]
    async with session_scope() as db:
        [c] = list(await db.scalars(select(Checkin).where(Checkin.kind == "product_reorder")))
    assert c.status == "scheduled"

    assert web.patch(f"/hub/api/products/{pid}", headers=h, json={"action": "servings_left", "servings_left": 4}
                     ).json()["badge"] == "Reorder soon"
    assert web.patch(f"/hub/api/products/{pid}", headers=h, json={"action": "new_pack"}).json()["days_left"] == 30
    assert web.patch(f"/hub/api/products/{pid}", headers=h, json={"action": "stop"}).json()["stopped"] is True
    assert web.get("/hub/api/summary", headers=h).json()["products"] == []

    bad = web.post("/hub/api/products", headers=h, json={"name": "X", "servings_total": 30,
                                                         "received_on": str(care_hub.today(user) + timedelta(days=3))})
    assert bad.status_code == 400 and "future" in bad.json()["detail"]
    assert web.post("/hub/api/products", headers=h, json={"name": "X", "servings_total": 0}).status_code == 422

    d = web.post("/hub/api/devices", headers=h).json()
    assert d["name"] == "PulseLoop tracker" and 0 < d["battery"] <= 100 and d["last_synced"].startswith("Today, ")
    assert web.get("/hub/api/summary", headers=h).json()["tiles"]["devices"] == 1
    assert web.delete(f"/hub/api/devices/{d['id']}", headers=h).status_code == 200
    assert web.get("/hub/api/summary", headers=h).json()["devices"] == []


async def test_one_user_cannot_touch_anothers_rows(channel, web):
    await consent(channel)
    token = await _link(channel)
    set_provider(FakeProvider([]))
    await handle_inbound(inbound("hi", wa_id="15551110000"))
    await handle_inbound(inbound("I Agree", wa_id="15551110000", button_id="consent:yes"))
    async with session_scope() as db:
        other = await db.scalar(select(User).where(User.wa_id == "15551110000"))
        p = UserProduct(user_id=other.id, name="Theirs", servings_total=30, received_on=care_hub.today(other))
        db.add(p)
        await db.flush()
        pid = str(p.id)
    h = _auth(token)
    assert web.patch(f"/hub/api/products/{pid}", headers=h, json={"action": "stop"}).status_code == 404
    assert web.patch("/hub/api/products/not-a-uuid", headers=h, json={"action": "stop"}).status_code == 404
    assert web.delete(f"/hub/api/devices/{pid}", headers=h).status_code == 404
    assert "Theirs" not in web.get("/hub/api/summary", headers=h).text


async def test_too_many_calls_are_slowed_down(channel, web, monkeypatch):
    monkeypatch.setattr(hub, "RATE_PER_MINUTE", 3)
    await consent(channel)
    token = await _link(channel)
    codes = [web.get("/hub/api/summary", headers=_auth(token)).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]


async def test_demo_carehub_seeds_the_mock_up_and_sends_the_link(channel, web):
    await consent(channel)
    set_provider(FakeProvider([]))
    await handle_inbound(inbound("#demo carehub Emily"))
    assert "sample My Care Hub data added" in channel.sent[-2]["text"]
    text = channel.sent[-1]["text"]
    assert "🌿 *My Care Hub* – 2 upcoming visits · 2 products · 1 device" in text
    token = text.split("/hub#t=")[1].split()[0]
    data = web.get("/hub/api/summary", headers=_auth(token)).json()
    botox, nutrition = data["services"]
    assert (botox["service"], botox["provider"], botox["with"], botox["own"]) == (
        "Botox treatment", "Essence Aesthetics & Wellness", "Claire Benson, RN", False)
    assert (nutrition["provider"], nutrition["kind"], nutrition["virtual"]) == (
        "Helix & Harvest", "Online nutrition and DNA-nutrition service", True)
    assert [(p["name"], p["days_left"], p["badge"], p["brand"]) for p in data["products"]] == [
        ("Brightwell Vitamin C", 8, "Reorder soon", "Brightwell Supplements"),
        ("Brightwell Probiotic", 22, "On track", "Brightwell Supplements")]
    assert all(p["reorder_url"] for p in data["products"]) and data["devices"][0]["name"] == "PulseLoop tracker"

    await handle_inbound(inbound("#demo carehub"))  # again: replaced, not doubled
    assert "2 upcoming visits · 2 products · 1 device" in channel.sent[-1]["text"]
    await handle_inbound(inbound("#reset"))
    assert web.get("/hub/api/summary", headers=_auth(token)).status_code == 401
