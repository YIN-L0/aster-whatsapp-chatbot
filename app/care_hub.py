"""My Care Hub data: products the user tracks (supply countdown + reorder reminder) and connected devices (demo).

Shared by WhatsApp (app/care.py, agent tools) and, later, the web page (docs/CARE_HUB.md §3). Deterministic: no LLM.
Aster only counts what the user told it – it never suggests doses or products.
"""

import hashlib
import math
import uuid
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import providers
from app.models import Checkin, UserDevice, UserProduct, User, utcnow

CATEGORIES = ("supplement", "skincare", "other")
DEMO_DEVICE = {"slug": "pulseloop", "name": "PulseLoop tracker"}
MAX_PRODUCTS = 20
REMIND_AT = time(10, 0)
SOON_DAYS = 3


def today(user: User) -> date:
    return datetime.now(ZoneInfo(user.timezone)).date()


def short_id(row_id: uuid.UUID) -> str:
    return str(row_id)[:8]


# ---------- products ----------

def supply(p: UserProduct, on: date) -> dict:
    """Days and servings left, run-out and reorder dates, and the badge, as of the user's local date `on`."""
    per_day = max(p.servings_per_day or 1, 1)
    days_total = p.servings_total / per_day
    used_days = max((on - p.received_on).days, 0)
    servings_left = max(p.servings_total - used_days * per_day, 0)
    days_left = max(math.floor(servings_left / per_day), 0)
    run_out = p.received_on + timedelta(days=math.floor(days_total))
    reorder_on = run_out - timedelta(days=p.lead_days)
    # "Soon" from SOON_DAYS before the reorder date (the mock-up: 8 days left, reorder in 2 → Reorder soon)
    badge = "Run out" if days_left == 0 else "Reorder soon" if days_left <= p.lead_days + SOON_DAYS else "On track"
    return {"days_left": days_left, "servings_left": servings_left, "days_total": math.floor(days_total),
            "run_out": run_out, "reorder_on": reorder_on, "badge": badge}


def _partner_for(name: str) -> dict | None:
    low = name.lower()
    for p in providers.catalog().values():
        if p.get("relationship", {}).get("type") == "partner" and any(
                n.lower() in low for n in [p["name"], *p.get("aliases", [])]):
            return p
    return None


async def products(db: AsyncSession, user: User, include_stopped: bool = False) -> list[UserProduct]:
    q = select(UserProduct).where(UserProduct.user_id == user.id)
    if not include_stopped:
        q = q.where(UserProduct.status == "active")
    return list(await db.scalars(q.order_by(UserProduct.created_at)))


async def find_product(db: AsyncSession, user: User, ref: str) -> UserProduct | None:
    """By short id, or by a name that matches exactly one active product."""
    ref = (ref or "").strip().lower()
    if not ref:
        return None
    items = await products(db, user)
    by_id = [p for p in items if short_id(p.id) == ref]
    if by_id:
        return by_id[0]
    named = [p for p in items if p.name.lower() == ref] or [p for p in items if ref in p.name.lower()]
    return named[0] if len(named) == 1 else None


async def plan_reorder(db: AsyncSession, user: User, p: UserProduct) -> Checkin | None:
    """(Re)plans the product's reorder reminder: cancels the unsent one, adds one for the reorder date at 10:00 local
    when that is still ahead. None when nothing was planned (stopped, reminders off, or already due)."""
    await db.execute(update(Checkin).where(Checkin.product_id == p.id, Checkin.status == "scheduled")
                     .values(status="cancelled"))
    if p.status != "active" or not user.proactive_opt_in:
        return None
    due = datetime.combine(supply(p, today(user))["reorder_on"], REMIND_AT, tzinfo=ZoneInfo(user.timezone))
    if due <= datetime.now(ZoneInfo(user.timezone)):
        return None
    c = Checkin(user_id=user.id, product_id=p.id, kind="product_reorder", due_at=due.astimezone(timezone.utc))
    db.add(c)
    await db.flush()
    return c


def _clean_url(url: str | None) -> str | None:
    url = (url or "").strip()[:300]
    if not url:
        return None
    return url if url.startswith(("http://", "https://")) else "https://" + url


async def add_product(db: AsyncSession, user: User, *, name: str, servings_total: int, servings_per_day: int = 1,
                      received_on: date | None = None, category: str = "supplement",
                      reorder_url: str | None = None) -> tuple[UserProduct | None, list[str]]:
    """Validates, saves and plans the reminder. Returns (product, problems)."""
    name = " ".join((name or "").split())[:80]
    received_on = received_on or today(user)
    problems = []
    if not name:
        problems.append("need the product name")
    if not isinstance(servings_total, int) or not 1 <= servings_total <= 1000:
        problems.append("servings_total must be a whole number from 1 to 1000")
    if not isinstance(servings_per_day, int) or not 1 <= servings_per_day <= 20:
        problems.append("servings_per_day must be a whole number from 1 to 20")
    if received_on > today(user):
        problems.append("received_on can't be in the future")
    elif received_on < today(user) - timedelta(days=365):
        problems.append("received_on is more than a year ago")
    if len(await products(db, user)) >= MAX_PRODUCTS:
        problems.append(f"at most {MAX_PRODUCTS} products")
    if problems:
        return None, problems
    partner = _partner_for(name)
    p = UserProduct(user_id=user.id, name=name, category=category if category in CATEGORIES else "other",
                    servings_total=servings_total, servings_per_day=servings_per_day, received_on=received_on,
                    provider_slug=partner["slug"] if partner else None,
                    reorder_url=_clean_url(reorder_url) or (partner.get("contact", {}).get("website") if partner else None))
    db.add(p)
    await db.flush()
    await plan_reorder(db, user, p)
    return p, []


async def restock(db: AsyncSession, user: User, p: UserProduct, *, received_on: date | None = None,
                  servings_total: int | None = None) -> None:
    """A new pack: the countdown starts again (same size unless a new one is given)."""
    if servings_total and 1 <= servings_total <= 1000:
        p.servings_total = servings_total
    p.received_on = min(received_on or today(user), today(user))
    p.status = "active"
    await plan_reorder(db, user, p)


async def set_servings_left(db: AsyncSession, user: User, p: UserProduct, left: int) -> None:
    """The user counted what's left: move the start date so the countdown matches."""
    left = max(0, min(left, p.servings_total))
    used_days = math.ceil((p.servings_total - left) / max(p.servings_per_day, 1))
    p.received_on = today(user) - timedelta(days=used_days)
    await plan_reorder(db, user, p)


async def change_product(db: AsyncSession, user: User, p: UserProduct, *, servings_per_day: int | None = None,
                         servings_total: int | None = None) -> list[str]:
    """Same pack, different numbers (e.g. 'actually I take 2 a day')."""
    problems = []
    if servings_per_day is not None and not (isinstance(servings_per_day, int) and 1 <= servings_per_day <= 20):
        problems.append("servings_per_day must be a whole number from 1 to 20")
    if servings_total is not None and not (isinstance(servings_total, int) and 1 <= servings_total <= 1000):
        problems.append("servings_total must be a whole number from 1 to 1000")
    if not (servings_per_day or servings_total):
        problems.append("give servings_per_day or servings_total")
    if problems:
        return problems
    left = supply(p, today(user))["servings_left"]  # what they have now stays the same
    p.servings_total = servings_total or p.servings_total
    p.servings_per_day = servings_per_day or p.servings_per_day
    await set_servings_left(db, user, p, left)
    return []


async def stop_product(db: AsyncSession, user: User, p: UserProduct) -> None:
    p.status = "stopped"
    await plan_reorder(db, user, p)


def product_line(user: User, p: UserProduct) -> str:
    s = supply(p, today(user))
    soon = s["badge"] != "On track"
    when = (f"reorder by {s['reorder_on']:%b %-d}" if s["reorder_on"] >= today(user) else "time to reorder") \
        if s["days_left"] else "ran out"
    return (f"• *{p.name}* – {s['days_left']} day{'' if s['days_left'] == 1 else 's'} left "
            f"({s['servings_left']} of {p.servings_total}) · {when}{' ⚠️' if soon else ''}")


def products_text(user: User, items: list[UserProduct]) -> str:
    if not items:
        return ("💊 You aren't tracking any products yet.\n\nTell me what you use – for example _\"Vitamin C, 30 "
                "tablets, 1 a day, got it on Dec 1\"_ – and I'll count down and remind you before it runs out.")
    return "💊 Your products\n\n" + "\n".join(product_line(user, p) for p in items) + \
        "\n\n_Got a new pack, or want to add or stop one? Just tell me._"


def reorder_text(user: User, p: UserProduct) -> str:
    s = supply(p, today(user))
    link = f"\n\nReorder: {p.reorder_url}" if p.reorder_url else ""
    return (f"Hi {user.first_name or 'there'}! 💊 Your *{p.name}* runs out around {s['run_out']:%b %-d} "
            f"({s['days_left']} days left) – a good time to reorder.{link}")


# ---------- devices (demo) ----------

async def devices(db: AsyncSession, user: User) -> list[UserDevice]:
    return list(await db.scalars(select(UserDevice).where(UserDevice.user_id == user.id)
                                 .order_by(UserDevice.connected_at)))


async def connect_demo_device(db: AsyncSession, user: User) -> UserDevice:
    for d in await devices(db, user):
        if d.provider_slug == DEMO_DEVICE["slug"]:
            return d
    d = UserDevice(user_id=user.id, provider_slug=DEMO_DEVICE["slug"], name=DEMO_DEVICE["name"], demo=True,
                   connected_at=utcnow())
    db.add(d)
    await db.flush()
    return d


def demo_metrics(user: User, d: UserDevice) -> dict:
    """Sample numbers that stay the same for a day (seeded by user, device and date). Not from a real device."""
    day = today(user)
    seed = int(hashlib.sha256(f"{user.id}|{d.id}|{day}".encode()).hexdigest(), 16)
    synced = datetime.combine(day, time(6 + seed % 4, (seed >> 4) % 60), tzinfo=ZoneInfo(user.timezone))
    sleep_min = 375 + (seed >> 8) % 120
    return {"last_synced": synced, "battery": 40 + (seed >> 16) % 59, "sleep": f"{sleep_min // 60}h {sleep_min % 60:02d}m",
            "steps": 4000 + (seed >> 24) % 7000, "recovery": 55 + (seed >> 32) % 41}


def devices_text(user: User, items: list[UserDevice]) -> str:
    if not items:
        return ("⌚ No devices connected.\n\nYou can connect a demo PulseLoop tracker to see how sleep, activity and "
                "recovery would show up here.")
    lines = []
    for d in items:
        m = demo_metrics(user, d)
        lines.append(f"• *{d.name}* – Connected · last synced {m['last_synced']:%-I:%M %p} · battery {m['battery']}%\n"
                     f"  Sleep {m['sleep']} · Activity {m['steps']:,} steps · Recovery {m['recovery']}/100")
    return "⌚ Your devices\n\n" + "\n".join(lines) + "\n\n_Illustrative demo · sample device data._"
