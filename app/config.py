from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Database: sqlite for local dev, Postgres on Render (postgres://... is normalised below)
    database_url: str = "sqlite+aiosqlite:///./aster_demo.db"

    # WhatsApp Cloud API
    wa_access_token: str = ""
    wa_phone_number_id: str = ""
    wa_app_secret: str = ""
    wa_verify_token: str = "aster-demo-verify"
    wa_graph_version: str = "v23.0"
    # Optional approved utility template for check-ins outside the 24h window
    wa_checkin_template: str = ""
    wa_template_lang: str = "en_US"

    # LLM
    llm_provider: str = "anthropic"  # anthropic | openai
    llm_fallback: bool = True  # if the main provider's API call fails, answer with the other one (when its key is set)
    anthropic_model: str = "claude-opus-5-5"
    anthropic_effort: str = "low"  # low | medium | high; empty = model default
    anthropic_speed: str = "fast"  # "fast" = fast mode (Opus only, ~2x price)
    anthropic_fallbacks: bool = True
    openai_model: str = "gpt-5"
    openai_reasoning_effort: str = "low"  # minimal | low | medium | high; empty for non-reasoning models (gpt-4.1)
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    # Voice notes -> text (uses OPENAI_API_KEY; the agent itself can still run on Anthropic)
    transcribe_model: str = "gpt-4o-mini-transcribe"
    # Simulated patients and eval judge – a different model from the bot under test
    sim_patient_provider: str = "openai"  # openai | anthropic
    sim_patient_model: str = ""  # default: gpt-5-mini / claude-sonnet-5-5
    eval_judge_provider: str = "openai"
    eval_judge_model: str = "gpt-5-mini"

    # Clinic / demo
    clinic_timezone: str = "America/Indiana/Indianapolis"
    privacy_policy_url: str = "https://aster-us.com/#/privacy"
    # Aster booking backend (Bot API v1). Empty = demo mock slots.
    booking_api_url: str = ""
    booking_api_key: str = ""
    # DEMO: the booking backend requires a birth date; the demo assumes adults and sends this instead of asking.
    # Empty = ask the patient. Must be emptied before real patients book.
    booking_default_birth_date: str = "1990-01-01"
    # Public address of this server, for calendar links. Empty = Render's / Railway's own URL, else localhost.
    public_base_url: str = ""
    # Turns a shared location pin into a ZIP code and city (OpenStreetMap); the pin itself is not stored.
    geocoder_url: str = "https://nominatim.openstreetmap.org/reverse"
    # Nearby search with prices (Claude web search, ~$0.05 a lookup). Off = the Google Maps link only.
    price_search: bool = True
    price_search_model: str = ""  # empty = ANTHROPIC_MODEL
    # The bot's WhatsApp number (digits, with country code), for "Reschedule"/"Cancel" links on the Care Hub page
    whatsapp_display_number: str = ""
    # My Care Hub on the Aster website (docs/CARE_HUB_WEBSITE.md): the key the website server sends as X-Site-Key.
    # Empty = the website API is off (404). HUB_FRAME_ORIGINS: sites allowed to show /hub in a frame.
    site_api_key: str = ""
    hub_frame_origins: str = "https://aster-us.com https://aster.navo7.com"
    staff_whatsapp_numbers: str = ""  # comma separated wa_ids that receive handoff alerts
    demo_mode: bool = True
    admin_token: str = "admin-key"
    checkin_send_window: str = "09:00-19:00"
    scheduler_interval_seconds: int = 30

    @property
    def async_database_url(self) -> str:
        url = self.database_url
        if url.startswith("postgres://"):
            url = "postgresql+asyncpg://" + url[len("postgres://"):]
        elif url.startswith("postgresql://"):
            url = "postgresql+asyncpg://" + url[len("postgresql://"):]
        if url.startswith("postgresql+asyncpg://"):
            url = _with_ssl(url)
        return url

    @property
    def staff_numbers(self) -> list[str]:
        return [n.strip().lstrip("+") for n in self.staff_whatsapp_numbers.split(",") if n.strip()]

    @property
    def whatsapp_enabled(self) -> bool:
        return bool(self.wa_access_token and self.wa_phone_number_id)


def _with_ssl(url: str) -> str:
    """asyncpg doesn't understand libpq's sslmode=…, and connects without TLS by default. Render's *external* database
    URLs (host with a domain, e.g. dpg-….oregon-postgres.render.com) require TLS, so those get ssl=require. Internal
    hosts without a domain (dpg-…-a, localhost, a docker service name) are left alone."""
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    if "sslmode" in query:
        query.setdefault("ssl", query.pop("sslmode"))
    host = parts.hostname or ""
    if "ssl" not in query and "." in host and host not in ("127.0.0.1",) and not host.endswith(".local"):
        query["ssl"] = "require"
    return urlunsplit(parts._replace(query=urlencode(query)))


@lru_cache
def get_settings() -> Settings:
    return Settings()
