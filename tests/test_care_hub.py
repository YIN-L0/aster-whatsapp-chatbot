"""My Care Hub in WhatsApp: tracked products with reorder reminders, demo devices, own appointments (H2,
docs/CARE_HUB.md §3)."""

import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from app import care_hub, followups
from app.commands import wipe_user_data
from app.db import session_scope
from app.llm import FakeProvider, set_provider
from app.models import Appointment, Checkin, User, UserDevice, UserProduct, utcnow
from app.pipeline import handle_inbound
from tests.conftest import inbound
from tests.test_location_calendar import consent, reply


def _ids(msg) -> list[str]:
    return [b["id"] for b in msg.get("buttons") or msg.get("rows") or []]


async def _user() -> User:
    async with session_scope() as db:
        return await db.scalar(select(User))


def _product(user, **kw) -> UserProduct:
    values = {"name": "Vitamin C", "servings_total": 30, "servings_per_day": 1, "received_on": care_hub.today(user)}
    return UserProduct(user_id=user.id, **(values | kw))


async def _checkins(kind="product_reorder") -> list[Checkin]:
    async with session_scope() as db:
        return list(await db.scalars(select(Checkin).where(Checkin.kind == kind).order_by(Checkin.created_at)))


async def _tell(text, *steps):
    set_provider(FakeProvider([*steps, reply("Done!")]))
    await handle_inbound(inbound(text))


# ---------- supply math ----------

@pytest.mark.parametrize("total,per_day,days_ago,left,servings,badge", [
    (30, 1, 22, 8, 8, "Reorder soon"),   # the mock-up's Vitamin C
    (30, 1, 8, 22, 22, "On track"),      # the mock-up's probiotic
    (60, 2, 10, 20, 40, "On track"),
    (30, 1, 40, 0, 0, "Run out"),
    (30, 1, 24, 6, 6, "Reorder soon"),   # exactly lead_days left
    (30, 1, 0, 30, 30, "On track"),
    (30, 1, 20, 10, 10, "On track"),     # reorder in 4 days: not yet
])
def test_supply_countdown(total, per_day, days_ago, left, servings, badge):
    on = date(2026, 12, 10)
    p = UserProduct(name="x", servings_total=total, servings_per_day=per_day, received_on=on - timedelta(days=days_ago),
                    lead_days=6)
    s = care_hub.supply(p, on)
    assert (s["days_left"], s["servings_left"], s["badge"]) == (left, servings, badge)
    assert s["run_out"] == p.received_on + timedelta(days=total // per_day)
    assert s["reorder_on"] == s["run_out"] - timedelta(days=6)


# ---------- tracking in chat ----------

async def test_track_product_saves_it_and_plans_the_reorder_reminder(channel):
    await consent(channel)
    user = await _user()
    got = (care_hub.today(user) - timedelta(days=2)).isoformat()
    fake = FakeProvider([[{"name": "track_product", "input": {"name": "Brightwell Vitamin D", "servings_total": 60,
                                                              "servings_per_day": 2, "received_on": got}}],
                         reply("Got it – I'll remind you.")])
    set_provider(fake)
    await handle_inbound(inbound("Please track my Brightwell vitamin D, 60 caps, 2 a day, got it 2 days ago"))
    result = json.loads([m for m in fake.calls[-1].messages if m["role"] == "tool_results"][-1]["content"][0][1])
    assert (result["status"], result["days_left"], result["servings_left"]) == ("tracking", 28, 56)
    async with session_scope() as db:
        p = await db.scalar(select(UserProduct))
    assert p.provider_slug == "brightwell" and p.reorder_url == "https://www.brightwell.example"
    [c] = await _checkins()
    due = c.due_at.astimezone(ZoneInfo(user.timezone))
    assert due.date() == date.fromisoformat(got) + timedelta(days=30 - 6) and due.hour == 10
    assert c.product_id == p.id and c.status == "scheduled"


async def test_bad_numbers_and_future_dates_are_refused(channel):
    await consent(channel)
    user = await _user()
    tomorrow = (care_hub.today(user) + timedelta(days=1)).isoformat()
    fake = FakeProvider([[{"name": "track_product", "input": {"name": "Zinc", "servings_total": 0}}],
                         [{"name": "track_product", "input": {"name": "Zinc", "servings_total": 30, "received_on": tomorrow}}],
                         reply("Could you check that?")])
    set_provider(fake)
    await handle_inbound(inbound("track zinc"))
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(UserProduct)) == 0
    tool_results = [m for m in fake.calls[-1].messages if m.get("role") == "tool_results"]
    assert "servings_total must be" in json.dumps(tool_results) and "future" in json.dumps(tool_results)


async def test_new_pack_restarts_the_countdown_and_stop_ends_reminders(channel):
    await consent(channel)
    user = await _user()
    async with session_scope() as db:
        p = _product(user, received_on=care_hub.today(user) - timedelta(days=20))
        db.add(p)
        await db.flush()
        await care_hub.plan_reorder(db, user, p)
    assert len(await _checkins()) == 1

    await _tell("I just got a new bottle of vitamin C",
                [{"name": "update_product", "input": {"product": "vitamin c", "action": "new_pack"}}])
    first, second = await _checkins()
    assert first.status == "cancelled" and second.status == "scheduled"
    async with session_scope() as db:
        assert care_hub.supply(await db.get(UserProduct, p.id), care_hub.today(user))["days_left"] == 30

    await _tell("I have 10 left", [{"name": "update_product", "input": {"product": care_hub.short_id(p.id),
                                                                       "action": "servings_left", "servings_left": 10}}])
    async with session_scope() as db:
        assert care_hub.supply(await db.get(UserProduct, p.id), care_hub.today(user))["days_left"] == 10

    await _tell("actually 2 a day", [{"name": "update_product", "input": {"product": "Vitamin C", "action": "change",
                                                                         "servings_per_day": 2}}])
    async with session_scope() as db:
        assert care_hub.supply(await db.get(UserProduct, p.id), care_hub.today(user))["days_left"] == 5
        assert await db.scalar(select(func.count()).select_from(UserProduct)) == 1

    await _tell("I stopped taking it", [{"name": "update_product", "input": {"product": "Vitamin C", "action": "stop"}}])
    assert all(c.status == "cancelled" for c in await _checkins())


async def test_no_reminder_when_reminders_are_off(channel):
    await consent(channel)
    await handle_inbound(inbound("STOP"))
    await _tell("track my fish oil, 90 caps", [{"name": "track_product", "input": {"name": "Fish oil", "servings_total": 90}}])
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(UserProduct)) == 1
    assert await _checkins() == []


async def test_the_agent_sees_what_is_tracked(channel):
    await consent(channel)
    user = await _user()
    async with session_scope() as db:
        db.add(_product(user, name="Probiotic"))
    fake = FakeProvider([reply("Sure.")])
    set_provider(fake)
    await handle_inbound(inbound("what am I tracking?"))
    assert "CARE HUB: products: [" in fake.calls[0].system or "CARE HUB: products: [" in json.dumps(
        fake.calls[0].messages, default=str)


# ---------- reminder ----------

async def test_due_reorder_reminder_is_sent_with_buttons_and_new_pack_works(channel):
    await consent(channel)
    user = await _user()
    async with session_scope() as db:
        p = _product(user, received_on=care_hub.today(user) - timedelta(days=24), reorder_url="https://shop.example/c")
        db.add(p)
        await db.flush()
        db.add(Checkin(user_id=user.id, product_id=p.id, kind="product_reorder", due_at=utcnow() - timedelta(minutes=1)))
    async with session_scope() as db:
        assert await followups.run_due(db) == 1
    msg = channel.sent[-1]
    assert "Your *Vitamin C* runs out around" in msg["text"] and "(6 days left)" in msg["text"]
    assert "Reorder: https://shop.example/c" in msg["text"]
    assert _ids(msg) == [f"care:restock:{care_hub.short_id(p.id)}", "care:products", "menu:open"]

    set_provider(FakeProvider([]))
    await handle_inbound(inbound("Got a new pack", button_id=_ids(msg)[0]))
    assert "restarted the countdown for *Vitamin C*: 30 days" in channel.sent[-1]["text"]
    assert [c.status for c in await _checkins()] == ["sent", "scheduled"]


async def test_reminder_for_a_stopped_product_is_not_sent(channel):
    await consent(channel)
    user = await _user()
    async with session_scope() as db:
        p = _product(user, status="stopped")
        db.add(p)
        await db.flush()
        db.add(Checkin(user_id=user.id, product_id=p.id, kind="product_reorder", due_at=utcnow() - timedelta(minutes=1)))
    sent = len(channel.sent)
    async with session_scope() as db:
        assert await followups.run_due(db) == 0
    assert len(channel.sent) == sent and (await _checkins())[0].status == "cancelled"


# ---------- WhatsApp lists ----------

async def test_my_products_my_devices_and_reminders_from_the_care_hub(channel):
    await consent(channel)
    user = await _user()
    set_provider(FakeProvider([]))  # buttons only: no LLM
    await handle_inbound(inbound("My Products", button_id="care:products"))
    assert "You aren't tracking any products yet" in channel.sent[-1]["text"]

    async with session_scope() as db:
        p = _product(user, received_on=care_hub.today(user) - timedelta(days=22))
        db.add(p)
        await db.flush()
        await care_hub.plan_reorder(db, user, p)
    await handle_inbound(inbound("My Products", button_id="care:products"))
    text = channel.sent[-1]["text"]
    assert "*Vitamin C* – 8 days left (8 of 30)" in text and "⚠️" in text

    await handle_inbound(inbound("My Reminders", button_id="care:reminders"))
    assert "Reorder reminder: Vitamin C" in channel.sent[-1]["text"]

    await handle_inbound(inbound("My Devices", button_id="care:devices"))
    assert "No devices connected" in channel.sent[-1]["text"] and _ids(channel.sent[-1])[0] == "care:device_on"
    await handle_inbound(inbound("Connect demo device", button_id="care:device_on"))
    await handle_inbound(inbound("Connect demo device", button_id="care:device_on"))  # twice = still one
    text = channel.sent[-1]["text"]
    assert "*PulseLoop tracker* – Connected" in text and "sample device data" in text
    first = text
    await handle_inbound(inbound("My Devices", button_id="care:devices"))
    assert channel.sent[-1]["text"] == first  # sample numbers stay the same within a day
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(UserDevice)) == 1
    await handle_inbound(inbound("Disconnect", button_id="care:device_off"))
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(UserDevice)) == 0


async def test_hub_row_is_renamed(channel):
    await consent(channel)
    set_provider(FakeProvider([]))
    await handle_inbound(inbound("HUB"))
    rows = {r["id"]: r for r in channel.sent[-1]["rows"]}
    assert rows["menu:care"]["title"] == "My Care Hub"


# ---------- own appointments ----------

async def test_own_appointment_can_be_moved_or_cancelled_but_not_a_clinic_booking(channel):
    await consent(channel)
    user = await _user()
    tz = ZoneInfo(user.timezone)
    async with session_scope() as db:
        own = Appointment(user_id=user.id, starts_at=utcnow() + timedelta(days=3), purpose="other",
                          source="user_reported", provider_slug="external", provider_name="Glow Med Spa",
                          service="Botox", location="123 Main St")
        clinic = Appointment(user_id=user.id, starts_at=utcnow() + timedelta(days=4), purpose="follow_up",
                             provider_name="Claire Benson")
        db.add_all([own, clinic])
        await db.flush()
        await followups.schedule_appointment_reminder(db, user, own)
    new = (datetime.now(tz) + timedelta(days=6)).replace(hour=14, minute=30, second=0, microsecond=0)
    fake = FakeProvider([[{"name": "update_appointment", "input": {
        "appointment": care_hub.short_id(own.id), "action": "reschedule", "start_local": f"{new:%Y-%m-%dT%H:%M}"}}],
        [{"name": "update_appointment", "input": {"appointment": care_hub.short_id(clinic.id), "action": "cancel"}}],
        reply("Moved!")])
    set_provider(fake)
    await handle_inbound(inbound("Please move my botox to next week Tuesday 2:30"))
    assert "CARE HUB" in json.dumps(fake.calls[0].messages, default=str) + fake.calls[0].system
    async with session_scope() as db:
        moved = await db.get(Appointment, own.id)
        assert moved.starts_at.astimezone(tz) == new
        assert (await db.get(Appointment, clinic.id)).status == "confirmed"  # clinic booking untouched
    reminders = await _checkins("appointment_reminder")
    assert any(c.status == "cancelled" for c in reminders) and any(c.status == "scheduled" for c in reminders)
    assert "clinic_booking" in json.dumps([m for m in fake.calls[-1].messages if m.get("role") == "tool_results"])
    assert "calendar" in channel.sent[-1]["text"].lower()

    await _tell("cancel it", [{"name": "update_appointment", "input": {"appointment": care_hub.short_id(own.id),
                                                                       "action": "cancel"}}])
    async with session_scope() as db:
        assert (await db.get(Appointment, own.id)).status == "cancelled"
    assert all(c.status != "scheduled" for c in await _checkins("appointment_reminder"))


async def test_wipe_deletes_products_and_devices(channel):
    await consent(channel)
    user = await _user()
    async with session_scope() as db:
        db.add_all([_product(user), UserDevice(user_id=user.id, name="PulseLoop tracker")])
    async with session_scope() as db:
        await wipe_user_data(db, await db.get(User, user.id))
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(UserProduct)) == 0
        assert await db.scalar(select(func.count()).select_from(UserDevice)) == 0
