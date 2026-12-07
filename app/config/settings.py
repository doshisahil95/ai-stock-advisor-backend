"""Centralized settings.

Looks for secrets in this order:
1. /etc/portfolio-advisor/secrets.env (production on EC2)
2. ./.env (local development on Mac)
"""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

EC2_SECRETS = Path("/etc/portfolio-advisor/secrets.env")
LOCAL_SECRETS = Path(__file__).resolve().parents[2] / ".env"

SECRETS_FILE = EC2_SECRETS if EC2_SECRETS.exists() else LOCAL_SECRETS


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(SECRETS_FILE),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # Anthropic
    ANTHROPIC_API_KEY: str
    # Sonnet 4.5 is RETIRED on the first-party Claude API (404 NotFoundError);
    # every dossier failed the 2026-12-06 run. claude-sonnet-4-6 is the
    # available same-price successor ($3/$15 per MTok). Haiku 4.5 remains
    # available and is used for the news classifier.
    ANTHROPIC_MODEL_PRIMARY: str = "claude-sonnet-4-6"
    ANTHROPIC_MODEL_FAST: str = "claude-haiku-4-5"

    # Tavily
    TAVILY_API_KEY: str
    # Per-fetch limits (defensive — Tavily PAYG has spending cap, but we cap calls too)
    TAVILY_MAX_RESULTS_PER_QUERY: int = 5
    TAVILY_SEARCH_DEPTH: str = "basic"  # "basic" = 1 credit; "advanced" = 2 credits
    TAVILY_DAILY_CALL_LIMIT: int = 200  # Hard ceiling per UTC day across all use cases

    # MongoDB
    MONGODB_URI: str
    MONGODB_DB_NAME: str = "portfolio"

    # Public ntfy.sh (for time-critical alerts — instant push with full content)
    NTFY_PUBLIC_URL: str = "https://ntfy.sh"
    NTFY_PUBLIC_TOPIC_PRICE: str
    NTFY_PUBLIC_TOPIC_NEWS: str
    NTFY_PUBLIC_TOPIC_ERRORS: str  # F4: cron health alerts (instant iOS push)
    NTFY_PUBLIC_TOPIC_DIGESTS: str  # F2b: weekly suggestions digest (instant iOS push)

    # Resend
    RESEND_API_KEY: str
    RESEND_FROM: str
    RESEND_TO: str  # single PRIMARY recipient; user_profile seed derives from this
    # #83 (#60 Part A): optional ADDITIONAL digest/alert recipients, comma-separated
    # in the secrets file (e.g. "advisor@example.com,spouse@example.com"). Additive
    # to RESEND_TO — when unset ("") every email path is byte-identical to before.
    # notify.email() puts these in BCC so recipients aren't exposed to each other,
    # de-duped and with the primary RESEND_TO stripped out. Per-message opt-out via
    # notify.email(include_cc=False) keeps operator/cron-health mail author-only.
    RESEND_CC: str = ""

    # Server binding
    TAILSCALE_IP: str = "100.107.240.8"
    API_PORT: int = 8000


settings = Settings()
