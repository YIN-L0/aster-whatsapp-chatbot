import asyncio

import httpx

from app.channels import RoutingChannel, set_channel, ConsoleChannel
from app.config import get_settings
from app.llm import FakeProvider, set_provider
from app.main import app


def _client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                             headers={"X-Demo-Key": get_settings().admin_token})


async def _wait_for(client, user_id, predicate, timeout=3.0):
    for _ in range(int(timeout / 0.05)):
        data = (await client.get("/chat/api/messages", params={"user_id": user_id})).json()
        if predicate(data):
            return data
        await asyncio.sleep(0.05)
    raise AssertionError(f"condition not met: {data}")


async def test_webchat_onboarding_and_reply():
    set_channel(RoutingChannel(ConsoleChannel(echo=False)))
    uid = "web123456789001"
    async with _client() as c:
        assert (await c.get("/chat", params={"key": "wrong"})).status_code == 403
        assert (await c.get("/chat", params={"key": get_settings().admin_token})).status_code == 200

        await c.post("/chat/api/send", json={"user_id": uid, "name": "Emily", "text": "hi"})
        data = await _wait_for(c, uid, lambda d: any(m["type"] == "buttons" for m in d["messages"]))
        consent = next(m for m in data["messages"] if m["type"] == "buttons")
        assert [b["id"] for b in consent["buttons"]] == ["consent:yes", "consent:no"]

        await c.post("/chat/api/send", json={"user_id": uid, "name": "Emily", "text": "I Agree",
                                             "button_id": "consent:yes"})
        set_provider(FakeProvider([{"messages": ["Botox starts at $13/unit."], "risk_level": 0,
                                    "risk_reason": "", "intents": ["service_question"]}]))
        await c.post("/chat/api/send", json={"user_id": uid, "name": "Emily", "text": "How much is Botox?"})
        data = await _wait_for(c, uid, lambda d: any("$13" in m["body"] for m in d["messages"]) and not d["pending"])
        assert data["messages"][-1]["dir"] == "out"

        # Emergency path works in web chat too, and shows up for staff.
        await c.post("/chat/api/send", json={"user_id": uid, "name": "Emily", "text": "my vision is blurry"})
        await _wait_for(c, uid, lambda d: any("911" in m["body"] for m in d["messages"]))
        staff = (await c.get("/chat/api/staff")).json()
        assert staff["handoffs"][0]["urgency"] == "emergency"

        assert (await c.post("/chat/api/send", json={"user_id": "15551234567", "text": "x"})).status_code == 400


async def test_webchat_entry_source_and_menu_list():
    set_channel(RoutingChannel(ConsoleChannel(echo=False)))
    set_provider(FakeProvider([]))
    uid = "web123456789002"
    async with _client() as c:
        await c.post("/chat/api/send", json={"user_id": uid, "name": "Ana", "text": "hi", "entry": "essence"})
        await _wait_for(c, uid, lambda d: any(m["type"] == "buttons" for m in d["messages"]) and not d["pending"])
        await c.post("/chat/api/send", json={"user_id": uid, "text": "I Agree", "button_id": "consent:yes"})
        data = await _wait_for(c, uid, lambda d: any("Welcome from Essence" in m["body"] for m in d["messages"]))
        await c.post("/chat/api/send", json={"user_id": uid, "text": "MENU"})
        data = await _wait_for(c, uid, lambda d: d["messages"][-1]["type"] == "list")
        rows = data["messages"][-1]["buttons"]
        assert data["messages"][-1]["list_button"] == "Your Longevity Hub"  # shown as the button that opens the rows
        assert rows[2]["id"] == "menu:care" and rows[2]["description"]


async def test_admin_can_delete_a_web_test_user_but_never_a_whatsapp_user():
    from sqlalchemy import func, select

    from app.db import session_scope
    from app.models import Message, User

    set_channel(RoutingChannel(ConsoleChannel(echo=False)))
    set_provider(FakeProvider([]))
    uid = "web123456789077"
    async with _client() as c:
        await c.post("/chat/api/send", json={"user_id": uid, "text": "hi"})
        await _wait_for(c, uid, lambda d: d["messages"])
        assert (await c.delete("/chat/api/user", params={"user_id": uid}, headers={"X-Demo-Key": "wrong"})).status_code == 403
        assert (await c.delete("/chat/api/user", params={"user_id": "15551230000"})).status_code == 400
        assert (await c.delete("/chat/api/user", params={"user_id": uid})).json() == {"deleted": uid}
        assert (await c.delete("/chat/api/user", params={"user_id": uid})).status_code == 404
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(User).where(User.wa_id == uid)) == 0
        assert await db.scalar(select(func.count()).select_from(Message)) == 0
