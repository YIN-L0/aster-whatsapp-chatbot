"""My Care Hub: the submenu, the user's appointments, products, devices and reminders. Deterministic: no LLM call.

Booking and treatment support need a clinic link and a mode switch, so those two live in app.router.
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import booking, care_hub, outbound
from app.channels import Button, ListRow, is_web_user
from app.handoff import create_handoff
from app.models import Appointment, Checkin, User, UserProduct, utcnow

MENU_TEXT = "My Care Hub – your visits, products and devices in one place. What do you need?"
MENU_BUTTON = "My Care Hub"
MENU_ROWS = [
    ListRow("care:appointments", "My Appointments", "See your upcoming visits"),
    ListRow("care:products", "My Products", "Supplies you track and when to reorder"),
    ListRow("care:devices", "My Devices", "Your connected wearables"),
    ListRow("care:reminders", "My Reminders", "Upcoming check-ins and reminders"),
    ListRow("care:book", "Book an Appointment", "Pick a time at Essence"),
    ListRow("care:treatment", "Treatment & Recovery", "Aftercare questions and check-ins"),
    ListRow("care:change", "Change or Cancel", "Change or cancel a visit"),
    ListRow("menu:open", "Back to Hub", "Return to the main menu"),
]
BACK = Button("menu:care", "Back to Care Hub")
MAX_LISTED = 10
CLINIC_PHONE = "(317) 555-0142"
LOOKUP_FAILED = "_I couldn't reach the clinic's booking system just now, so this may not be up to date._"


async def send_menu(db: AsyncSession, user: User) -> None:
    await outbound.send_list(db, user, MENU_TEXT, MENU_BUTTON, MENU_ROWS)


def _local(user: User, value: datetime) -> datetime:
    return value.astimezone(ZoneInfo(user.timezone))


def _words(code: str) -> str:
    return code.replace("_", " ").replace("-", " ").capitalize()


def _line(user: User, a: Appointment) -> dict:
    external = a.source == "user_reported"
    what = (a.service if external else _words(a.service or a.purpose)) or "Appointment"
    note = " (awaiting clinic confirmation)" if a.status == "pending" else ""
    where = f" at {a.location}" if a.location else ""
    return {"start": _local(user, a.starts_at), "text": f"{what} · {a.provider_name}{where}{note}",
            "clinic": not external}


async def appointments(db: AsyncSession, user: User, links: dict) -> tuple[list[dict], bool]:
    """Upcoming appointments, soonest first, and whether the clinic lookup failed.

    With a booking backend, it is the source of truth for clinic bookings. It is searched by phone number, so only for
    Essence clients on WhatsApp, where the number is verified. Otherwise Aster's own records are shown."""
    local = await booking.upcoming_appointments(db, user.id, statuses=("confirmed", "pending"))
    api = booking.api_adapter()
    remote, failed = None, False
    if api and "essence" in links and not is_web_user(user.wa_id):
        try:
            remote = await api.appointments_for(f"+{user.wa_id}")
        except booking.BookingError:
            failed = True
    if remote is None:
        out = [_line(user, a) for a in local]
    else:
        out = [_line(user, a) for a in local if a.source != "aster_api"]
        for a in remote:
            start = datetime.fromisoformat(a["start"])
            if start.tzinfo is None:
                start = start.replace(tzinfo=api.tz)
            if a["status"] in ("SCHEDULED", "PENDING") and start >= utcnow():
                note = " (awaiting clinic confirmation)" if a["status"] == "PENDING" else ""
                out.append({"start": _local(user, start), "clinic": True,
                            "text": f"{a['service']['name']} · {a['doctor']['name']}{note}"})
    return sorted(out, key=lambda x: x["start"]), failed


def _listing(items: list[dict]) -> str:
    return "\n".join(f"• *{booking.fmt_slot(x['start'])}* – {x['text']}" for x in items[:MAX_LISTED])


async def send_appointments(db: AsyncSession, user: User, links: dict) -> None:
    items, failed = await appointments(db, user, links)
    if items:
        text = f"📅 Your upcoming appointments\n\n{_listing(items)}"
        buttons = [Button("care:book", "Book new"), Button("care:change", "Change or cancel"), BACK]
    else:
        text = "I don't see any upcoming appointments for you."
        buttons = [Button("care:book", "Book appointment"), BACK]
    if failed:
        text += f"\n\n{LOOKUP_FAILED}"
    await outbound.send_buttons(db, user, text, buttons)


async def send_reminders(db: AsyncSession, user: User) -> None:
    if not user.proactive_opt_in:
        await outbound.send_buttons(db, user, "Check-ins and reminders are paused. Send *START* to turn them back on.",
                                    [BACK])
        return
    rows = await db.scalars(select(Checkin).where(Checkin.user_id == user.id, Checkin.status == "scheduled",
                                                  Checkin.due_at >= utcnow()).order_by(Checkin.due_at))
    lines = []
    for c in list(rows)[:MAX_LISTED]:
        if c.kind == "product_reorder":
            p = await db.get(UserProduct, c.product_id)
            if p is None or p.status != "active":
                continue
            what = f"Reorder reminder: {p.name}"
        elif c.kind == "appointment_reminder":
            a = await db.get(Appointment, c.appointment_id)
            if a is None or a.status != "confirmed":
                continue
            what = f"Reminder for your appointment on {booking.fmt_slot(_local(user, a.starts_at))}"
        else:
            what = "Recovery check-in" + (f" (Day {c.day_offset})" if c.day_offset is not None else "")
        lines.append(f"• *{booking.fmt_slot(_local(user, c.due_at))}* – {what}")
    text = ("🔔 Coming up\n\n" + "\n".join(lines) + "\n\nReply *STOP* to pause them." if lines
            else "You don't have any check-ins or reminders scheduled.")
    await outbound.send_buttons(db, user, text, [BACK])


async def request_change(db: AsyncSession, user: User, links: dict) -> None:
    """Aster can't move or cancel a booking yet: the clinic team follows up. Appointments the user booked elsewhere
    are theirs to change."""
    items, _ = await appointments(db, user, links)
    clinic = [x for x in items if x["clinic"]]
    if clinic:
        await create_handoff(db, user, reason="booking_change", urgency="routine", team="essence",
                             note="User wants to change or cancel a booking. Upcoming: "
                                  + "; ".join(f"{booking.fmt_slot(x['start'])} {x['text']}" for x in clinic[:MAX_LISTED]))
        text = ("I can't change or cancel bookings myself yet, so I've asked the Essence team to contact you. You can "
                f"also call the clinic at {CLINIC_PHONE}.")
    elif items:
        text = "Those appointments weren't booked through me, so please contact the provider directly to change them."
    else:
        text = ("I don't see any upcoming appointments for you. If you booked with Essence another way, please call "
                f"the clinic at {CLINIC_PHONE}.")
    await outbound.send_buttons(db, user, text, [BACK])


async def send_products(db: AsyncSession, user: User) -> None:
    items = await care_hub.products(db, user)
    buttons = [Button(f"care:restock:{care_hub.short_id(items[0].id)}", "Got a new pack")] if len(items) == 1 else []
    await outbound.send_buttons(db, user, care_hub.products_text(user, items), buttons + [BACK])


async def send_devices(db: AsyncSession, user: User) -> None:
    items = await care_hub.devices(db, user)
    first = (Button("care:device_off", "Disconnect") if items else Button("care:device_on", "Connect demo device"))
    await outbound.send_buttons(db, user, care_hub.devices_text(user, items), [first, BACK])


async def connect_device(db: AsyncSession, user: User) -> None:
    await care_hub.connect_demo_device(db, user)
    await send_devices(db, user)


async def disconnect_devices(db: AsyncSession, user: User) -> None:
    for d in await care_hub.devices(db, user):
        await db.delete(d)
    await outbound.send_buttons(db, user, "Done – your device is disconnected.", [BACK])


async def restock(db: AsyncSession, user: User, ref: str) -> None:
    p = await care_hub.find_product(db, user, ref)
    if p is None:
        await outbound.send_buttons(db, user, "I couldn't find that product any more.", [BACK])
        return
    await care_hub.restock(db, user, p)
    s = care_hub.supply(p, care_hub.today(user))
    await outbound.send_buttons(db, user, f"Great – I've restarted the countdown for *{p.name}*: {s['days_left']} days, "
                                f"I'll remind you around {s['reorder_on']:%b %-d}.", [Button("care:products", "My products"), BACK])
