"""My Care Hub web page and its API (docs/CARE_HUB.md §3.3–3.5).

Login is a private link sent in WhatsApp: /hub#t=<token>. The token sits after "#", so browsers never send it in the
page request; the page script sends it as a Bearer header to the API. Only its SHA-256 is stored. A new link revokes
the user's older ones; links expire after 7 days; "Sign out of Hub" (Privacy & Settings) revokes all of them.
Real actions (reschedule, cancel) go back to the chat; the page only changes products and the demo device.
"""

import hashlib
import secrets
import time
import uuid
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import cal, care, care_hub, providers
from app.channels import is_web_user
from app.config import get_settings
from app.db import session_scope
from app.models import Appointment, HubToken, User, UserDevice, UserProduct, utcnow
from app.places import public_base_url

router = APIRouter(prefix="/hub")
PAGE = Path(__file__).parent / "static" / "hub.html"
LINK_DAYS = 7
RATE_PER_MINUTE = 60
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex",
           "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"}
_calls: dict[str, deque] = defaultdict(deque)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def revoke_all(db: AsyncSession, user: User) -> None:
    await db.execute(update(HubToken).where(HubToken.user_id == user.id, HubToken.revoked_at.is_(None))
                     .values(revoked_at=utcnow()))


async def new_link(db: AsyncSession, user: User) -> str:
    """A fresh private link; the user's older links stop working."""
    await revoke_all(db, user)
    token = secrets.token_urlsafe(32)
    db.add(HubToken(user_id=user.id, token_hash=_hash(token), expires_at=utcnow() + timedelta(days=LINK_DAYS)))
    await db.flush()
    return f"{public_base_url()}/hub#t={token}"


async def _user_for(db: AsyncSession, authorization: str | None) -> User:
    token = (authorization or "").removeprefix("Bearer ").strip()
    if not token or len(token) > 100:
        raise HTTPException(status_code=401, detail="missing")
    key = _hash(token)
    calls = _calls[key]
    now = time.monotonic()
    while calls and now - calls[0] > 60:
        calls.popleft()
    if len(calls) >= RATE_PER_MINUTE:
        raise HTTPException(status_code=429, detail="slow down")
    calls.append(now)
    row = await db.scalar(select(HubToken).where(HubToken.token_hash == key))
    if row is None or row.revoked_at is not None or _aware(row.expires_at) <= utcnow():
        raise HTTPException(status_code=401, detail="expired")
    user = await db.get(User, row.user_id)
    if user is None or not user.health_consent:
        raise HTTPException(status_code=401, detail="expired")
    row.last_used_at = utcnow()
    return user


# ---------- what the page shows ----------

def _day(d: date) -> str:
    return f"{d:%B %-d, %Y}"


def _when(dt: datetime) -> str:
    return f"{dt:%B %-d, %Y} · {dt:%-I:%M %p}"


def _chat_link(user: User, text: str) -> str | None:
    number = "".join(c for c in get_settings().whatsapp_display_number if c.isdigit())
    if not number or is_web_user(user.wa_id):
        return None
    return f"https://wa.me/{number}?text={quote(text)}"


async def _services(db: AsyncSession, user: User) -> list[dict]:
    items, _ = await care.appointments(db, user, set(await care_links(db, user)))
    out = []
    for x in items:
        short = f"{x['start']:%b %-d, %-I:%M %p}"
        resched = f"I'd like to reschedule my {x['service']} on {short}."
        cancel = f"I'd like to cancel my {x['service']} on {short}."
        calendar = None
        if x["id"]:
            appt = await db.get(Appointment, x["id"])
            if appt and appt.status == "confirmed":
                calendar = {"ics": cal.ics_url(appt), "google": cal.google_url(appt)}
        virtual = bool(x["location"] and "virtual" in x["location"].lower())
        out.append({
            "id": str(x["id"]) if x["id"] else None, "service": x["service"], "provider": x["provider"],
            "with": x["with"], "kind": x["kind"], "status": x["status"], "own": not x["clinic"],
            "when": _when(x["start"]), "start": x["start"].isoformat(), "location": x["location"],
            "virtual": virtual, "website": x["website"], "calendar": calendar,
            "requests": {"reschedule": {"text": resched, "link": _chat_link(user, resched)},
                         "cancel": {"text": cancel, "link": _chat_link(user, cancel)}},
        })
    return out


async def care_links(db: AsyncSession, user: User) -> list[str]:
    from app.router import provider_links

    return await provider_links(db, user)


def _product(user: User, p: UserProduct) -> dict:
    s = care_hub.supply(p, care_hub.today(user))
    partner = providers.get(p.provider_slug) if p.provider_slug else None
    return {
        "id": str(p.id), "name": p.name, "category": p.category.capitalize(),
        "brand": partner["name"] if partner else None, "days_left": s["days_left"], "days_total": s["days_total"],
        "servings_left": s["servings_left"], "servings_total": p.servings_total, "per_day": p.servings_per_day,
        "received_on": _day(p.received_on), "run_out": _day(s["run_out"]), "reorder_on": _day(s["reorder_on"]),
        "badge": s["badge"], "reorder_url": p.reorder_url,
    }


def _device(user: User, d: UserDevice) -> dict:
    m = care_hub.demo_metrics(user, d)
    return {"id": str(d.id), "name": d.name, "features": "Sleep · Activity · Recovery", "demo": d.demo,
            "last_synced": f"Today, {m['last_synced']:%-I:%M %p}", "battery": m["battery"],
            "insights": {"sleep": m["sleep"], "steps": m["steps"], "recovery": m["recovery"]}}


async def summary(db: AsyncSession, user: User) -> dict:
    services = await _services(db, user)
    products = [_product(user, p) for p in await care_hub.products(db, user)]
    devices = [_device(user, d) for d in await care_hub.devices(db, user)]
    return {
        "first_name": user.first_name,
        "tiles": {"visits": len(services), "products": len(products), "devices": len(devices)},
        "services": services, "products": products, "devices": devices,
        "chat": _chat_link(user, "Hi Aster"),
        "today": _day(care_hub.today(user)),
    }


def summary_line(data: dict) -> str:
    t = data["tiles"]
    plural = lambda n, word: f"{n} {word}{'' if n == 1 else 's'}"  # noqa: E731
    return (f"{plural(t['visits'], 'upcoming visit')} · {plural(t['products'], 'product')} · "
            f"{plural(t['devices'], 'device')}")


# ---------- routes ----------

class ProductIn(BaseModel):
    name: str = Field(max_length=80)
    servings_total: int = Field(ge=1, le=1000)
    servings_per_day: int = Field(default=1, ge=1, le=20)
    received_on: date | None = None
    category: str = Field(default="supplement", max_length=16)
    reorder_url: str | None = Field(default=None, max_length=300)


class ProductChange(BaseModel):
    action: str = Field(pattern="^(new_pack|servings_left|stop)$")
    servings_left: int | None = Field(default=None, ge=0, le=1000)


@router.get("", response_class=HTMLResponse)
async def page():
    return HTMLResponse(PAGE.read_text(encoding="utf-8"), headers=HEADERS)


@router.get("/api/summary")
async def api_summary(authorization: str | None = Header(default=None)):
    async with session_scope() as db:
        user = await _user_for(db, authorization)
        return _json(await summary(db, user))


async def _own_product(db: AsyncSession, user: User, pid: str) -> UserProduct:
    try:
        p = await db.get(UserProduct, uuid.UUID(pid))
    except ValueError:
        p = None
    if p is None or p.user_id != user.id or p.status != "active":
        raise HTTPException(status_code=404)
    return p


@router.post("/api/products")
async def api_add_product(body: ProductIn, authorization: str | None = Header(default=None)):
    async with session_scope() as db:
        user = await _user_for(db, authorization)
        p, problems = await care_hub.add_product(
            db, user, name=body.name, servings_total=body.servings_total, servings_per_day=body.servings_per_day,
            received_on=body.received_on, category=body.category, reorder_url=body.reorder_url)
        if problems:
            raise HTTPException(status_code=400, detail="; ".join(problems))
        return _json(_product(user, p))


@router.patch("/api/products/{pid}")
async def api_change_product(pid: str, body: ProductChange, authorization: str | None = Header(default=None)):
    async with session_scope() as db:
        user = await _user_for(db, authorization)
        p = await _own_product(db, user, pid)
        if body.action == "new_pack":
            await care_hub.restock(db, user, p)
        elif body.action == "servings_left":
            if body.servings_left is None:
                raise HTTPException(status_code=400, detail="servings_left is needed")
            await care_hub.set_servings_left(db, user, p, body.servings_left)
        else:
            await care_hub.stop_product(db, user, p)
            return _json({"id": pid, "stopped": True})
        return _json(_product(user, p))


@router.post("/api/devices")
async def api_connect_device(authorization: str | None = Header(default=None)):
    async with session_scope() as db:
        user = await _user_for(db, authorization)
        return _json(_device(user, await care_hub.connect_demo_device(db, user)))


@router.delete("/api/devices/{did}")
async def api_disconnect_device(did: str, authorization: str | None = Header(default=None)):
    async with session_scope() as db:
        user = await _user_for(db, authorization)
        try:
            d = await db.get(UserDevice, uuid.UUID(did))
        except ValueError:
            d = None
        if d is None or d.user_id != user.id:
            raise HTTPException(status_code=404)
        await db.delete(d)
        return _json({"id": did, "disconnected": True})


def _json(data: dict) -> JSONResponse:
    return JSONResponse(data, headers=HEADERS)
