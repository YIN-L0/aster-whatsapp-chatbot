"""My Care Hub on the Aster website: linking codes, the site API, the frame and website items (W1,
docs/CARE_HUB_WEBSITE.md)."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import hub, site_hub
from app.config import get_settings
from app.db import session_scope
from app.llm import FakeProvider, set_provider
from app.main import app
from app.models import HubToken, SiteLink, SiteLinkCode, User, utcnow
from app.pipeline import handle_inbound
from tests.conftest import inbound
from tests.test_location_calendar import consent

KEY = {"X-Site-Key": "site-secret"}
ACCOUNT = "patient-42"


@pytest.fixture
def web(monkeypatch):
    monkeypatch.setattr(get_settings(), "site_api_key", "site-secret")
    monkeypatch.setattr(get_settings(), "whatsapp_display_number", "+1 317 555 0199")
    for bucket in (hub._calls, site_hub._calls, site_hub._codes, site_hub._wrong):
        bucket.clear()
    set_provider(FakeProvider([]))
    with TestClient(app) as client:
        yield client


def _code(web, account=ACCOUNT) -> str:
    r = web.post("/hub/api/site/link-code", json={"account_id": account}, headers=KEY)
    assert r.status_code == 200, r.text
    return r.json()["code"]


async def _linked(channel, web, account=ACCOUNT) -> str:
    await consent(channel)
    code = _code(web, account)
    await handle_inbound(inbound(f"LINK {code}"))
    return code


def _token(url: str) -> str:
    return url.split("#t=")[1].split("&")[0]


async def test_link_code_then_whatsapp_link_then_embedded_hub(channel, web):
    assert web.get("/hub/api/site/status", params={"account_id": ACCOUNT}, headers=KEY).json() == \
        {"linked": False, "name": None}
    r = web.post("/hub/api/site/link-code", json={"account_id": ACCOUNT}, headers=KEY).json()
    assert len(r["code"]) == 6 and r["code"].isdigit() and r["expires_in"] == 600
    assert r["whatsapp_url"] == f"https://wa.me/13175550199?text=LINK%20{r['code']}"
    async with session_scope() as db:
        row = await db.scalar(select(SiteLinkCode))
        assert row.code_hash != r["code"] and len(row.code_hash) == 64  # only the hash is stored

    await consent(channel)
    await handle_inbound(inbound(f"link {r['code'][:3]} {r['code'][3:]}"))
    assert "now connected to *My Care Hub*" in channel.sent[-1]["text"]
    assert web.get("/hub/api/site/status", params={"account_id": ACCOUNT}, headers=KEY).json() == \
        {"linked": True, "name": "Emily"}

    s = web.post("/hub/api/site/session", headers=KEY, json={
        "account_id": ACCOUNT, "manage_url": "https://aster-us.com/#/my-requests",
        "items": [{"reference": "AST-1001", "service": "Facial", "provider": "Dr. Lee",
                   "location": "Essence, Indianapolis", "start": "2026-12-20T15:00:00", "status": "PENDING"},
                  {"service": "Consultation"}]}).json()
    assert s["url"].endswith("&embed=1") and "/hub#t=" in s["url"] and s["expires_in"] == 7200
    data = web.get("/hub/api/summary", headers={"Authorization": "Bearer " + _token(s["url"])}).json()
    assert data["tiles"]["visits"] == 2
    first, second = data["site_services"]
    assert (first["service"], first["reference"], first["status"]) == ("Facial", "AST-1001", "pending")
    assert first["when"] == "December 20, 2026 · 3:00 PM" and second["when"] is None
    assert data["manage_url"] == "https://aster-us.com/#/my-requests"


async def test_a_whatsapp_link_has_no_website_items(channel, web):
    await consent(channel)
    await handle_inbound(inbound("Open My Care Hub", button_id="care:web"))
    token = channel.sent[-1]["text"].split("/hub#t=")[1].split()[0]
    data = web.get("/hub/api/summary", headers={"Authorization": "Bearer " + token}).json()
    assert data["site_services"] == [] and data["manage_url"] is None


async def test_manage_url_must_be_on_the_website(channel, web):
    await _linked(channel, web)
    s = web.post("/hub/api/site/session", headers=KEY, json={
        "account_id": ACCOUNT, "manage_url": "https://evil.example/#/my-requests"}).json()
    data = web.get("/hub/api/summary", headers={"Authorization": "Bearer " + _token(s["url"])}).json()
    assert data["manage_url"] is None


@pytest.mark.parametrize("headers", [{}, {"X-Site-Key": "wrong"}])
async def test_a_wrong_site_key_is_refused(web, headers):
    assert web.get("/hub/api/site/status", params={"account_id": ACCOUNT}, headers=headers).status_code == 401
    assert web.post("/hub/api/site/link-code", json={"account_id": ACCOUNT}, headers=headers).status_code == 401


async def test_the_site_api_is_off_without_a_key(web, monkeypatch):
    monkeypatch.setattr(get_settings(), "site_api_key", "")
    assert web.get("/hub/api/site/status", params={"account_id": ACCOUNT}, headers=KEY).status_code == 404


async def test_session_needs_a_link(web):
    r = web.post("/hub/api/site/session", json={"account_id": ACCOUNT}, headers=KEY)
    assert r.status_code == 409


async def test_wrong_or_expired_or_used_codes_do_not_link(channel, web):
    await consent(channel)
    code = _code(web)
    async with session_scope() as db:
        (await db.scalar(select(SiteLinkCode))).expires_at = utcnow() - timedelta(seconds=1)
    await handle_inbound(inbound(f"LINK {code}"))
    assert "didn't work" in channel.sent[-1]["text"]

    old = _code(web)
    new = _code(web)  # a new code makes the older one stop working
    await handle_inbound(inbound(f"LINK {old}"))
    assert "didn't work" in channel.sent[-1]["text"]
    await handle_inbound(inbound(f"LINK {new}"))
    assert "now connected" in channel.sent[-1]["text"]
    await handle_inbound(inbound(f"LINK {new}"))  # used
    assert "didn't work" in channel.sent[-1]["text"]


async def test_too_many_wrong_codes_wait(channel, web):
    await consent(channel)
    code = _code(web)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(site_hub.WRONG_TRIES_PER_HOUR):
        await handle_inbound(inbound(f"LINK {wrong}"))
    await handle_inbound(inbound(f"LINK {code}"))
    assert "Too many tries" in channel.sent[-1]["text"]


async def test_too_many_codes_are_refused(web):
    for _ in range(site_hub.CODES_PER_HOUR):
        _code(web)
    r = web.post("/hub/api/site/link-code", json={"account_id": ACCOUNT}, headers=KEY)
    assert r.status_code == 429


async def test_link_needs_consent(channel, web):
    code = _code(web)
    await handle_inbound(inbound(f"LINK {code}"))
    async with session_scope() as db:
        assert await db.scalar(select(SiteLink)) is None


async def test_unlink_from_the_website_ends_its_session(channel, web):
    await _linked(channel, web)
    url = web.post("/hub/api/site/session", json={"account_id": ACCOUNT}, headers=KEY).json()["url"]
    auth = {"Authorization": "Bearer " + _token(url)}
    assert web.get("/hub/api/summary", headers=auth).status_code == 200
    assert web.delete("/hub/api/site/link", params={"account_id": ACCOUNT}, headers=KEY).json() == {"linked": False}
    assert web.get("/hub/api/summary", headers=auth).status_code == 401
    assert web.get("/hub/api/site/status", params={"account_id": ACCOUNT}, headers=KEY).json()["linked"] is False


async def test_sign_out_in_whatsapp_disconnects_the_website(channel, web):
    await _linked(channel, web)
    url = web.post("/hub/api/site/session", json={"account_id": ACCOUNT}, headers=KEY).json()["url"]
    await handle_inbound(inbound("Sign out of Hub", button_id="care:signout"))
    assert "website account is disconnected too" in channel.sent[-1]["text"]
    assert web.get("/hub/api/summary", headers={"Authorization": "Bearer " + _token(url)}).status_code == 401
    assert web.get("/hub/api/site/status", params={"account_id": ACCOUNT}, headers=KEY).json()["linked"] is False


async def test_a_whatsapp_link_keeps_the_website_session_and_a_new_session_ends_the_old(channel, web):
    await _linked(channel, web)
    first = web.post("/hub/api/site/session", json={"account_id": ACCOUNT}, headers=KEY).json()["url"]
    await handle_inbound(inbound("Open My Care Hub", button_id="care:web"))
    assert web.get("/hub/api/summary", headers={"Authorization": "Bearer " + _token(first)}).status_code == 200
    second = web.post("/hub/api/site/session", json={"account_id": ACCOUNT}, headers=KEY).json()["url"]
    assert web.get("/hub/api/summary", headers={"Authorization": "Bearer " + _token(first)}).status_code == 401
    assert web.get("/hub/api/summary", headers={"Authorization": "Bearer " + _token(second)}).status_code == 200


async def test_relinking_the_account_to_another_user_moves_it(channel, web):
    await _linked(channel, web)
    code = _code(web)
    await handle_inbound(inbound("hi", wa_id="15559990000", name="Sam"))
    await handle_inbound(inbound("I Agree", wa_id="15559990000", name="Sam", button_id="consent:yes"))
    await handle_inbound(inbound(f"LINK {code}", wa_id="15559990000", name="Sam"))
    async with session_scope() as db:
        link = await db.scalar(select(SiteLink))
        sam = await db.scalar(select(User).where(User.wa_id == "15559990000"))
        assert link.user_id == sam.id


async def test_hub_page_may_only_be_framed_by_the_website(channel, web):
    page = web.get("/hub")
    assert page.headers["content-security-policy"] == "frame-ancestors https://aster-us.com https://aster.navo7.com"
    assert "x-frame-options" not in page.headers
    await _linked(channel, web)
    url = web.post("/hub/api/site/session", json={"account_id": ACCOUNT}, headers=KEY).json()["url"]
    api = web.get("/hub/api/summary", headers={"Authorization": "Bearer " + _token(url)})
    assert api.headers["x-frame-options"] == "DENY"


async def test_delete_my_data_removes_the_link(channel, web):
    await _linked(channel, web)
    from app import commands

    async with session_scope() as db:
        user = await db.scalar(select(User))
        await commands.wipe_user_data(db, user)
    async with session_scope() as db:
        assert await db.scalar(select(SiteLink)) is None
        assert await db.scalar(select(HubToken)) is None


async def test_website_items_are_erased_when_the_session_ends(channel, web):
    await _linked(channel, web)
    items = {"account_id": ACCOUNT, "items": [{"service": "Facial"}]}
    web.post("/hub/api/site/session", json=items, headers=KEY)
    async with session_scope() as db:
        row = await db.scalar(select(HubToken).where(HubToken.source == "site"))
        row.expires_at = utcnow() - timedelta(seconds=1)
    async with session_scope() as db:
        await site_hub.forget_expired_site_items(db)
    async with session_scope() as db:
        assert (await db.scalar(select(HubToken).where(HubToken.source == "site"))).site_items is None

    web.post("/hub/api/site/session", json=items, headers=KEY)
    web.delete("/hub/api/site/link", params={"account_id": ACCOUNT}, headers=KEY)  # disconnect erases them too
    async with session_scope() as db:
        rows = list(await db.scalars(select(HubToken).where(HubToken.source == "site")))
        assert rows and all(r.site_items is None for r in rows)
