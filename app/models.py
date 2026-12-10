"""ORM models for the demo build (a subset of docs/DATA_MODEL.md).

Raw data (messages), structured data (journeys, journal, symptoms) and AI reasoning
(agent_runs, pending_actions) live in separate tables.
"""

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import JSON, Boolean, Date, ForeignKey, Integer, String, Text, UniqueConstraint, Uuid
from sqlalchemy import DateTime as _DateTime
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> uuid.UUID:
    return uuid.uuid4()


class DateTime(TypeDecorator):
    """Always stores UTC and always returns timezone-aware UTC datetimes (SQLite drops tzinfo otherwise)."""

    impl = _DateTime(timezone=True)
    cache_ok = True

    def __init__(self, timezone: bool = True) -> None:  # signature-compatible with sqlalchemy.DateTime
        super().__init__()

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime not allowed")
        return value.astimezone(timezone.utc)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class User(TimestampMixin, Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    wa_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    display_name: Mapped[str | None] = mapped_column(String(120))
    first_name: Mapped[str | None] = mapped_column(String(80))
    # Asked once before the first real booking
    full_name: Mapped[str | None] = mapped_column(String(120))
    birth_date: Mapped[str | None] = mapped_column(String(10))  # YYYY-MM-DD
    phone: Mapped[str | None] = mapped_column(String(20))  # E.164, only needed for web-chat users
    timezone: Mapped[str] = mapped_column(String(64), default="America/Indiana/Indianapolis")
    # ai | human (handoff in progress) | paused (user sent STOP for proactive messages)
    conversation_mode: Mapped[str] = mapped_column(String(16), default="ai")
    onboarding_state: Mapped[str] = mapped_column(String(24), default="new")  # new|consent_pending|declined|active
    health_consent: Mapped[bool] = mapped_column(Boolean, default=False)
    proactive_opt_in: Mapped[bool] = mapped_column(Boolean, default=True)
    is_test_user: Mapped[bool] = mapped_column(Boolean, default=True)
    # Where the user came from: essence | helix_harvest | direct | unknown (docs/COMPANION_REDESIGN.md §6.1)
    entry_source: Mapped[str | None] = mapped_column(String(32), default="unknown")
    # none | companion | post_treatment – which module the chat is in; progress lives in its own tables
    active_mode: Mapped[str | None] = mapped_column(String(16), default="none")
    # When the user last picked a mode themselves (menu, buttons, commands) – a check-in sent earlier doesn't override it
    mode_chosen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Separate from proactive_opt_in (service check-ins). Only ever set by an explicit yes, never by silence.
    marketing_opt_in: Mapped[bool | None] = mapped_column(Boolean, default=False)
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when a message arrives after a long gap; cleared once that turn is processed (resume, §7)
    returned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Where they are, for nearby searches: ZIP / city / state only – a shared pin's coordinates are never stored
    location_zip: Mapped[str | None] = mapped_column(String(10))
    location_city: Mapped[str | None] = mapped_column(String(80))
    location_state: Mapped[str | None] = mapped_column(String(2))


class Message(TimestampMixin, Base):
    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    direction: Mapped[str] = mapped_column(String(4))  # in | out
    wa_message_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    type: Mapped[str] = mapped_column(String(24), default="text")  # text|button_reply|template|buttons|media|system
    body: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict | None] = mapped_column(JSON)
    sender: Mapped[str] = mapped_column(String(16), default="user")  # user|aster_ai|aster_system|staff
    status: Mapped[str] = mapped_column(String(16), default="received")  # received|processed|ignored
    delivery_status: Mapped[str | None] = mapped_column(String(16))
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    checkin_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class Journey(TimestampMixin, Base):
    __tablename__ = "journeys"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    treatment_slug: Mapped[str] = mapped_column(String(64))
    treatment_label_raw: Mapped[str] = mapped_column(String(200))
    treatment_date: Mapped[date] = mapped_column(Date)
    area: Mapped[str | None] = mapped_column(String(120))
    product: Mapped[str | None] = mapped_column(String(120))
    provider_name: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(16), default="active")  # active|completed|cancelled
    is_primary: Mapped[bool] = mapped_column(Boolean, default=True)
    protocol_version: Mapped[str | None] = mapped_column(String(80))
    visibility: Mapped[str] = mapped_column(String(16), default="private")
    source: Mapped[str] = mapped_column(String(24), default="user_reported")  # user_reported|demo_seed
    provider_slug: Mapped[str | None] = mapped_column(String(32), default="essence")  # NULL in old rows = essence
    # The one-time "I can also help with your health goals" offer after a check-in wrap-up (Module 1 → 2)
    companion_invited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PendingAction(TimestampMixin, Base):
    __tablename__ = "pending_actions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(32))  # create_journey|update_journey
    payload: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="awaiting_user")
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class JournalEntry(TimestampMixin, Base):
    __tablename__ = "journal_entries"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    journey_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("journeys.id", ondelete="CASCADE"), index=True)
    checkin_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    day_post_treatment: Mapped[int] = mapped_column(Integer)
    summary: Mapped[str] = mapped_column(Text)
    patient_quote: Mapped[str | None] = mapped_column(Text)
    mood: Mapped[str | None] = mapped_column(String(16))
    risk_level: Mapped[int] = mapped_column(Integer, default=0)
    extracted_by: Mapped[str] = mapped_column(String(8), default="ai")
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    source_message_ids: Mapped[list | None] = mapped_column(JSON)


class SymptomObservation(TimestampMixin, Base):
    __tablename__ = "symptom_observations"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    journal_entry_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("journal_entries.id", ondelete="CASCADE"))
    journey_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("journeys.id", ondelete="CASCADE"), index=True)
    symptom_code: Mapped[str] = mapped_column(String(48))
    present: Mapped[bool] = mapped_column(Boolean)
    severity: Mapped[str | None] = mapped_column(String(16))  # none|mild|moderate|severe
    frequency: Mapped[str | None] = mapped_column(String(64))
    body_area: Mapped[str | None] = mapped_column(String(64))
    status_change: Mapped[str | None] = mapped_column(String(16))  # new|improving|same|worsening|resolved
    computed_trend: Mapped[str | None] = mapped_column(String(16))
    free_text: Mapped[str | None] = mapped_column(Text)
    day_post_treatment: Mapped[int] = mapped_column(Integer)


class Checkin(TimestampMixin, Base):
    __tablename__ = "checkins"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    journey_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("journeys.id", ondelete="CASCADE"))
    appointment_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    product_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)  # for product_reorder
    kind: Mapped[str] = mapped_column(String(24), default="recovery")  # recovery|appointment_reminder|product_reorder
    protocol_step: Mapped[int | None] = mapped_column(Integer)
    day_offset: Mapped[int | None] = mapped_column(Integer)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[str] = mapped_column(String(16), default="scheduled")  # scheduled|sent|answered|missed|cancelled
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Appointment(TimestampMixin, Base):
    """A booking. source=demo_mock for mock slots, aster_api for bookings made in the booking backend."""

    __tablename__ = "appointments"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    journey_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    purpose: Mapped[str] = mapped_column(String(32))  # consultation|follow_up|new_treatment
    provider_name: Mapped[str] = mapped_column(String(120))
    notes: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="confirmed")  # confirmed|pending
    source: Mapped[str] = mapped_column(String(16), default="demo_mock")
    service: Mapped[str | None] = mapped_column(String(64))
    external_ref: Mapped[str | None] = mapped_column(String(64))  # the booking backend's appointment ref
    provider_slug: Mapped[str | None] = mapped_column(String(32), default="essence")
    # Appointments the user told Aster about (source=user_reported, provider_slug=external) for the calendar file
    location: Mapped[str | None] = mapped_column(String(200))
    duration_minutes: Mapped[int | None] = mapped_column(Integer)
    website: Mapped[str | None] = mapped_column(String(200))


class Handoff(TimestampMixin, Base):
    __tablename__ = "handoffs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    journey_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reason: Mapped[str] = mapped_column(String(32))
    urgency: Mapped[str] = mapped_column(String(16))  # routine|urgent|emergency
    status: Mapped[str] = mapped_column(String(16), default="open")
    summary: Mapped[str] = mapped_column(Text)
    risk_signals: Mapped[dict | None] = mapped_column(JSON)
    notified: Mapped[bool] = mapped_column(Boolean, default=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    team: Mapped[str | None] = mapped_column(String(32), default="essence")  # essence | aster | <provider slug>


class AgentRun(TimestampMixin, Base):
    __tablename__ = "agent_runs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(24))  # main|checkin_opener
    provider: Mapped[str] = mapped_column(String(24))
    model: Mapped[str] = mapped_column(String(64))
    prompt_version: Mapped[str] = mapped_column(String(24))
    tool_calls: Mapped[list | None] = mapped_column(JSON)
    output: Mapped[dict | None] = mapped_column(JSON)
    risk_rule: Mapped[int] = mapped_column(Integer, default=0)
    risk_agent: Mapped[int] = mapped_column(Integer, default=0)
    risk_final: Mapped[int] = mapped_column(Integer, default=0)
    postcheck_violations: Mapped[list | None] = mapped_column(JSON)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    reply_ms: Mapped[int | None] = mapped_column(Integer)  # patient's message received → first reply sent
    error: Mapped[str | None] = mapped_column(Text)


# ---------- companion (docs/COMPANION_REDESIGN.md §6–7) ----------


class ProviderLink(TimestampMixin, Base):
    """The user's relationship with a provider. Being an Essence client is a link, not a kind of user."""

    __tablename__ = "provider_links"
    __table_args__ = (UniqueConstraint("user_id", "provider_slug"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    provider_slug: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))  # referred | self_reported | verified | declined
    source: Mapped[str] = mapped_column(String(24))  # entry_code | user_button | record_lookup
    records_consent: Mapped[bool] = mapped_column(Boolean, default=False)  # may Aster look up this provider's records
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ProfileFact(TimestampMixin, Base):
    """Long-term profile: one row per answer. The current value has superseded_at = NULL; older rows are history."""

    __tablename__ = "profile_facts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    key: Mapped[str] = mapped_column(String(48))  # a slot in app/assessment_rules/companion.yaml
    value: Mapped[dict] = mapped_column(JSON)
    source: Mapped[str] = mapped_column(String(24), default="user")  # user | provider_record
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    source_message_ids: Mapped[list | None] = mapped_column(JSON)


class UserGoal(TimestampMixin, Base):
    __tablename__ = "user_goals"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(32))  # a goal in companion.yaml
    label_raw: Mapped[str | None] = mapped_column(String(200))  # the user's own words
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | achieved | dropped
    is_focus: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class CompanionAssessment(TimestampMixin, Base):
    """Progress only – the answers themselves are ProfileFacts, so they're reused and never asked twice."""

    __tablename__ = "companion_assessments"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    goal: Mapped[str] = mapped_column(String(32))
    # in_progress | paused | plan_active | abandoned
    status: Mapped[str] = mapped_column(String(16), default="in_progress")
    current_slot: Mapped[str | None] = mapped_column(String(48))
    asked_slots: Mapped[list] = mapped_column(JSON, default=list)
    skipped_slots: Mapped[list] = mapped_column(JSON, default=list)
    intro_shown: Mapped[bool] = mapped_column(Boolean, default=False)
    rules_version: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Plan(TimestampMixin, Base):
    """A personal plan. Never contains providers, products or prices (app.companion.validate_plan)."""

    __tablename__ = "plans"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    assessment_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    goal: Mapped[str] = mapped_column(String(32))
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | superseded
    confidence: Mapped[str] = mapped_column(String(16))  # preliminary | standard
    # situation_summary, priorities, daily_habits, weekly_habits, metrics, limitations
    content: Mapped[dict] = mapped_column(JSON)
    review_after: Mapped[date | None] = mapped_column(Date)
    based_on: Mapped[list | None] = mapped_column(JSON)  # profile fact ids
    rules_version: Mapped[str | None] = mapped_column(String(64))
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class ReferralOffer(TimestampMixin, Base):
    """Every time Aster offers or shows provider options. A decline blocks new offers for that need for a while."""

    __tablename__ = "referral_offers"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    need: Mapped[str] = mapped_column(String(32))  # a need code in app/providers.py
    # offered | accepted | declined | options_shown | contact_shared
    status: Mapped[str] = mapped_column(String(16))
    providers_shown: Mapped[list | None] = mapped_column(JSON)
    source_mode: Mapped[str | None] = mapped_column(String(16))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PriceLookup(TimestampMixin, Base):
    """A cached nearby price search (app/price_search.py): the same service near the same area is reused for 24 h."""

    __tablename__ = "price_lookups"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    query_key: Mapped[str] = mapped_column(String(120), index=True)
    area_key: Mapped[str] = mapped_column(String(60))
    result: Mapped[dict] = mapped_column(JSON)


class UserProduct(TimestampMixin, Base):
    """A product the user told Aster about (My Care Hub → My Products). Aster only counts what they said: days left,
    run-out and a reorder reminder. Never doses or advice (docs/CARE_HUB.md §3.2)."""

    __tablename__ = "user_products"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(80))
    category: Mapped[str] = mapped_column(String(16), default="supplement")  # supplement|skincare|other
    provider_slug: Mapped[str | None] = mapped_column(String(32))  # a partner in app/provider_catalog, if it is theirs
    servings_total: Mapped[int] = mapped_column(Integer)
    servings_per_day: Mapped[int] = mapped_column(Integer, default=1)
    received_on: Mapped[date] = mapped_column(Date)
    reorder_url: Mapped[str | None] = mapped_column(String(300))
    lead_days: Mapped[int] = mapped_column(Integer, default=6)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active|stopped


class UserDevice(TimestampMixin, Base):
    """A connected wearable. Demo only for now: the numbers shown are sample data (docs/CARE_HUB.md §3.2)."""

    __tablename__ = "user_devices"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    provider_slug: Mapped[str] = mapped_column(String(32), default="pulseloop")
    name: Mapped[str] = mapped_column(String(60))
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    demo: Mapped[bool] = mapped_column(Boolean, default=True)


class HubToken(TimestampMixin, Base):
    """A My Care Hub web link (docs/CARE_HUB.md §3.3). Only the SHA-256 of the token is stored; the token itself is
    only in the link sent to the user."""

    __tablename__ = "hub_tokens"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # "site" = opened from the Aster website (docs/CARE_HUB_WEBSITE.md); empty = a WhatsApp link
    source: Mapped[str | None] = mapped_column(String(16))
    # Site tokens only: the patient's website appointment requests, sent by the website when it opened the hub
    site_items: Mapped[dict | None] = mapped_column(JSON)


class SiteLink(TimestampMixin, Base):
    """An Aster website account linked to this WhatsApp user with a LINK code (docs/CARE_HUB_WEBSITE.md §4)."""

    __tablename__ = "site_links"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SiteLinkCode(TimestampMixin, Base):
    """A 6-digit linking code shown on the website. Only its SHA-256 is stored; it works once, for 10 minutes."""

    __tablename__ = "site_link_codes"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    code_hash: Mapped[str] = mapped_column(String(64), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
