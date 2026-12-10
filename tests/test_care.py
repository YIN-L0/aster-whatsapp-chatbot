"""My Care & Follow-ups: appointments, reminders and change requests (app/care.py)."""

from datetime import timedelta

import httpx
from sqlalchemy import select

from app import booking
from app.config import get_settings
from app.db import session_scope
from app.llm import FakeProvider, set_provider
from app.models import Appointment, Checkin, Handoff, User, utcnow
from app.pipeline import handle_inbound
from tests.conftest import inbound


async def _essence_user(channel) -> User:
    set_provider(FakeProvider([]))  # nothing here may call the LLM
    await handle_inbound(inbound("Hi (ESS)"))
    await handle_inbound(inbound("I Agree", button_id="consent:yes"))
    async with session_scope() as db:
        return await db.scalar(select(User))


def _appt(user, days, **kw) -> Appointment:
    values = {"purpose": "follow_up", "provider_name": "Claire Benson", **kw}
    return Appointment(user_id=user.id, starts_at=utcnow() + timedelta(days=days), **values)


async def _tap(title, button_id):
    await handle_inbound(inbound(title, button_id=button_id))


async def test_only_upcoming_appointments_are_listed(channel):
    user = await _essence_user(channel)
    async with session_scope() as db:
        db.add_all([
            _appt(user, -3, purpose="consultation", provider_name="Past Provider"),
            _appt(user, 5),
            _appt(user, 9, status="pending", service="botox", source="aster_api"),
            _appt(user, 2, source="user_reported", service="Dentist", provider_name="Dr. Lee", location="12 Main St"),
        ])
    await _tap("My Appointments", "care:appointments")
    shown = channel.sent[-1]
    assert "Past Provider" not in shown["text"]
    lines = [line for line in shown["text"].splitlines() if line.startswith("•")]
    assert "Dentist · Dr. Lee at 12 Main St" in lines[0] and "Follow up · Claire Benson" in lines[1]
    assert "Botox" in lines[2] and "awaiting clinic confirmation" in lines[2]
    assert [b["id"] for b in shown["buttons"]] == ["care:book", "care:change", "menu:care"]
    assert all(len(b["title"]) <= 20 for b in shown["buttons"])
    async with session_scope() as db:
        assert len(await booking.upcoming_appointments(db, user.id)) == 2  # the agent no longer sees past ones


async def test_change_or_cancel_alerts_the_clinic_only_for_clinic_bookings(channel):
    user = await _essence_user(channel)
    async with session_scope() as db:
        db.add(_appt(user, 2, source="user_reported", service="Dentist", provider_name="Dr. Lee"))
    await _tap("Change or Cancel", "care:change")
    assert "contact the provider directly" in channel.sent[-1]["text"]
    async with session_scope() as db:
        assert await db.scalar(select(Handoff)) is None
        db.add(_appt(user, 5))
    await _tap("Change or Cancel", "care:change")
    assert "asked the Essence team" in channel.sent[-1]["text"]
    async with session_scope() as db:
        h = await db.scalar(select(Handoff))
        assert (h.team, h.reason) == ("essence", "booking_change")
        assert "Follow up · Claire Benson" in h.summary and "Dentist" not in h.summary


async def test_reminders_list_what_is_scheduled_and_respect_stop(channel):
    user = await _essence_user(channel)
    async with session_scope() as db:
        db.add_all([
            Checkin(user_id=user.id, kind="recovery", day_offset=3, due_at=utcnow() + timedelta(days=1)),
            Checkin(user_id=user.id, kind="recovery", day_offset=1, due_at=utcnow() - timedelta(days=1), status="sent"),
        ])
    await _tap("My Reminders", "care:reminders")
    text = channel.sent[-1]["text"]
    assert "Recovery check-in (Day 3)" in text and "Day 1" not in text
    async with session_scope() as db:
        (await db.scalar(select(User))).proactive_opt_in = False
    await _tap("My Reminders", "care:reminders")
    assert "paused" in channel.sent[-1]["text"]


async def test_booking_backend_is_the_source_for_clinic_bookings(channel, monkeypatch):
    user = await _essence_user(channel)
    async with session_scope() as db:
        db.add(_appt(user, 4, source="aster_api", service="stale-local-copy"))
    soon = (utcnow() + timedelta(days=3)).isoformat()
    old = (utcnow() - timedelta(days=3)).isoformat()
    row = {"service": {"name": "HydraFacial"}, "doctor": {"name": "Claire Benson"}, "status": "SCHEDULED"}
    state = {"status": 200}

    def backend(request):
        return httpx.Response(state["status"], json=[{**row, "start": soon}, {**row, "start": old}]
                              if state["status"] == 200 else {"code": "BOOM"})

    monkeypatch.setattr(get_settings(), "booking_api_url", "https://booking.example/api/bot/v1")
    monkeypatch.setattr(booking.ApiBookingAdapter, "transport", httpx.MockTransport(backend))
    await _tap("My Appointments", "care:appointments")
    text = channel.sent[-1]["text"]
    assert text.count("HydraFacial") == 1 and "Stale local copy" not in text

    state["status"] = 500  # backend down: show Aster's own record and say it may be out of date
    await _tap("My Appointments", "care:appointments")
    assert "Stale local copy" in channel.sent[-1]["text"] and "couldn't reach" in channel.sent[-1]["text"]
