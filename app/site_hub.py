"""My Care Hub on the Aster website (docs/CARE_HUB_WEBSITE.md).

The website server (never the browser) calls these endpoints with X-Site-Key. A website account is linked to a
WhatsApp user once, with a 6-digit code the patient sends to Aster as "LINK 123456". After that the website asks for
a short-lived hub token and shows /hub#t=…&embed=1 in a frame on its own page, together with the patient's website
appointment requests, which it sends along (kept only with that token).
"""

import hashlib
import hmac
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import hub, outbound
from app.config import get_settings
from app.db import session_scope
from app.models import HubToken, SiteLink, SiteLinkCode, User, utcnow
from app.places import public_base_url

router = APIRouter(prefix="/hub/api/site")
CODE_MINUTES = 10
SITE_TOKEN_HOURS = 2
CODES_PER_HOUR = 5
CALLS_PER_MINUTE = 60
WRONG_TRIES_PER_HOUR = 5
LINK_RE = re.compile(r"^\s*link\s+(\d{3})\s?(\d{3})\s*$", re.IGNORECASE)
HEADERS = {"Cache-Control": "no-store"}

_calls: dict[str, deque] = defaultdict(deque)
_codes: dict[str, deque] = defaultdict(deque)
_wrong: dict[str, deque] = defaultdict(deque)


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _hit(bucket: dict[str, deque], key: str, limit: int, seconds: int) -> bool:
    """Counts one call; False if the key already used its limit in the window."""
    q = bucket[key]
    now = time.monotonic()
    while q and now - q[0] > seconds:
        q.popleft()
    if len(q) >= limit:
        return False
    q.append(now)
    return True


def _full(bucket: dict[str, deque], key: str, limit: int, seconds: int) -> bool:
    """True if the key already used its limit in the window (does not count a call)."""
    q = bucket[key]
    now = time.monotonic()
    while q and now - q[0] > seconds:
        q.popleft()
    return len(q) >= limit


def _wa_link(text: str) -> str | None:
    number = "".join(c for c in get_settings().whatsapp_display_number if c.isdigit())
    return f"https://wa.me/{number}?text={quote(text)}" if number else None


def frame_origins() -> list[str]:
    """https origins, plus http://localhost ones (only for a local test of the website)."""
    ok = ("https://", "http://localhost:", "http://127.0.0.1:")
    return [o.rstrip("/") for o in get_settings().hub_frame_origins.split() if o.startswith(ok)]


# ---------- linking (also used by the WhatsApp LINK command) ----------

async def new_code(db: AsyncSession, account_id: str) -> str:
    """A fresh code for the account; its older unused codes stop working. Never the same as another live code."""
    now = utcnow()
    await db.execute(update(SiteLinkCode).where(SiteLinkCode.account_id == account_id,
                                                SiteLinkCode.used_at.is_(None)).values(used_at=now))
    while True:
        code = f"{secrets.randbelow(1_000_000):06d}"
        taken = await db.scalar(select(SiteLinkCode.id).where(
            SiteLinkCode.code_hash == _hash(code), SiteLinkCode.used_at.is_(None), SiteLinkCode.expires_at > now))
        if not taken:
            break
    db.add(SiteLinkCode(account_id=account_id, code_hash=_hash(code),
                        expires_at=now + timedelta(minutes=CODE_MINUTES)))
    await db.flush()
    return code


async def link_user(db: AsyncSession, user: User, code: str) -> str:
    """Redeems a code sent in WhatsApp. Returns "linked", "wrong" or "slow"."""
    key = str(user.id)
    if _full(_wrong, key, WRONG_TRIES_PER_HOUR, 3600):
        return "slow"
    now = utcnow()
    row = await db.scalar(select(SiteLinkCode).where(
        SiteLinkCode.code_hash == _hash(code), SiteLinkCode.used_at.is_(None), SiteLinkCode.expires_at > now))
    if row is None:
        _hit(_wrong, key, WRONG_TRIES_PER_HOUR, 3600)
        return "wrong"
    _wrong.pop(key, None)  # a good code clears the wrong tries
    row.used_at = now
    link = await db.scalar(select(SiteLink).where(SiteLink.account_id == row.account_id))
    if link and link.user_id != user.id:
        await _revoke_site_tokens(db, link.user_id)
    if link is None:
        link = SiteLink(account_id=row.account_id, user_id=user.id, linked_at=now)
        db.add(link)
    link.user_id, link.linked_at = user.id, now
    await db.flush()
    return "linked"


async def handle_link_message(db: AsyncSession, user: User, text: str) -> bool:
    """The WhatsApp message "LINK 123456". True if it was one."""
    m = LINK_RE.match(text or "")
    if not m:
        return False
    if not user.health_consent:
        await outbound.send_text(db, user, "Please accept the privacy notice first – then send the code again.",
                                 sender="aster_system")
        return True
    result = await link_user(db, user, m.group(1) + m.group(2))
    if result == "linked":
        text = ("✅ Your Aster website account is now connected to *My Care Hub*.\n\n"
                "Go back to the website – your visits, products and devices are there now. You can disconnect it on "
                "that page, or with *Sign out of Hub* in Privacy & Settings.")
    elif result == "slow":
        text = "Too many tries – please wait an hour, then get a new code on the website."
    else:
        text = ("That code didn't work – it may have expired (codes last 10 minutes). Please get a new one on the "
                "Aster website (My Care Hub) and send it again.")
    await outbound.send_text(db, user, text, sender="aster_system")
    return True


async def _revoke_site_tokens(db: AsyncSession, user_id) -> None:
    """Ends the user's website sessions and erases the website appointments they carried."""
    await db.execute(update(HubToken).where(HubToken.user_id == user_id, HubToken.source == "site")
                     .values(revoked_at=func.coalesce(HubToken.revoked_at, utcnow()), site_items=None))


async def forget_expired_site_items(db: AsyncSession) -> None:
    """Website appointments are kept only while their 2-hour session lasts."""
    await db.execute(update(HubToken).where(HubToken.source == "site", HubToken.site_items.is_not(None),
                                            HubToken.expires_at <= utcnow()).values(site_items=None))


async def unlink_user(db: AsyncSession, user: User) -> int:
    """Removes every website link of the user (Sign out of Hub). Returns how many there were."""
    links = list(await db.scalars(select(SiteLink).where(SiteLink.user_id == user.id)))
    for link in links:
        await db.delete(link)
    await _revoke_site_tokens(db, user.id)
    return len(links)


async def wipe(db: AsyncSession, user: User) -> None:
    accounts = list(await db.scalars(select(SiteLink.account_id).where(SiteLink.user_id == user.id)))
    if accounts:
        await db.execute(delete(SiteLinkCode).where(SiteLinkCode.account_id.in_(accounts)))
    await db.execute(delete(SiteLink).where(SiteLink.user_id == user.id))


# ---------- the website's API ----------

def _check(key: str | None, account_id: str) -> None:
    expected = get_settings().site_api_key
    if not expected:
        raise HTTPException(status_code=404)
    if not key or not hmac.compare_digest(key.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="bad site key")
    if not account_id or len(account_id) > 64 or not account_id.isprintable():
        raise HTTPException(status_code=400, detail="account_id is needed")
    if not _hit(_calls, account_id, CALLS_PER_MINUTE, 60):
        raise HTTPException(status_code=429, detail="slow down")


async def _linked_user(db: AsyncSession, account_id: str) -> User | None:
    link = await db.scalar(select(SiteLink).where(SiteLink.account_id == account_id))
    return await db.get(User, link.user_id) if link else None


class AccountIn(BaseModel):
    account_id: str = Field(max_length=64)


class SiteItem(BaseModel):
    reference: str | None = Field(default=None, max_length=40)
    service: str = Field(max_length=120)
    provider: str | None = Field(default=None, max_length=120)
    location: str | None = Field(default=None, max_length=200)
    start: datetime | None = None
    status: str | None = Field(default=None, max_length=30)


class SessionIn(BaseModel):
    account_id: str = Field(max_length=64)
    items: list[SiteItem] = Field(default_factory=list, max_length=50)
    manage_url: str | None = Field(default=None, max_length=300)


def _manage_url(url: str | None) -> str | None:
    """Only a page on one of the website's own origins (it is shown as a link inside the hub)."""
    if not url:
        return None
    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}".lower()
    return url if parts.scheme == "https" and origin in [o.lower() for o in frame_origins()] else None


@router.get("/status")
async def api_status(account_id: str = "", x_site_key: str | None = Header(default=None)):
    _check(x_site_key, account_id)
    async with session_scope() as db:
        user = await _linked_user(db, account_id)
        ok = user is not None and user.health_consent
        return JSONResponse({"linked": ok, "name": (user.first_name if ok else None)}, headers=HEADERS)


@router.post("/link-code")
async def api_link_code(body: AccountIn, x_site_key: str | None = Header(default=None)):
    _check(x_site_key, body.account_id)
    if not _hit(_codes, body.account_id, CODES_PER_HOUR, 3600):
        raise HTTPException(status_code=429, detail="too many codes – try again later")
    async with session_scope() as db:
        code = await new_code(db, body.account_id)
    return JSONResponse({"code": code, "expires_in": CODE_MINUTES * 60, "message": f"LINK {code}",
                         "whatsapp_url": _wa_link(f"LINK {code}")}, headers=HEADERS)


@router.post("/session")
async def api_session(body: SessionIn, x_site_key: str | None = Header(default=None)):
    _check(x_site_key, body.account_id)
    async with session_scope() as db:
        user = await _linked_user(db, body.account_id)
        if user is None or not user.health_consent:
            raise HTTPException(status_code=409, detail="not linked")
        await forget_expired_site_items(db)
        await _revoke_site_tokens(db, user.id)
        token = secrets.token_urlsafe(32)
        items = [i.model_dump(mode="json") for i in body.items]
        db.add(HubToken(user_id=user.id, token_hash=hub._hash(token), source="site",
                        expires_at=utcnow() + timedelta(hours=SITE_TOKEN_HOURS),
                        site_items={"items": items, "manage_url": _manage_url(body.manage_url)}))
    return JSONResponse({"url": f"{public_base_url()}/hub#t={token}&embed=1",
                         "expires_in": SITE_TOKEN_HOURS * 3600}, headers=HEADERS)


@router.delete("/link")
async def api_unlink(account_id: str = "", x_site_key: str | None = Header(default=None)):
    _check(x_site_key, account_id)
    async with session_scope() as db:
        link = await db.scalar(select(SiteLink).where(SiteLink.account_id == account_id))
        if link:
            await _revoke_site_tokens(db, link.user_id)
            await db.delete(link)
    return JSONResponse({"linked": False}, headers=HEADERS)
