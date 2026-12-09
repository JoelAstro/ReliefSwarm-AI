"""Application configuration settings."""

from dataclasses import dataclass, field
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _parse_cors_origins() -> tuple[str, ...]:
    raw = os.getenv(
        "CORS_ORIGINS",
        "http://127.0.0.1:5173,http://localhost:5173,https://relief-bazaar-dashboard.onrender.com",
    )
    origins = tuple(o.strip() for o in raw.split(",") if o.strip())
    return origins or ("http://127.0.0.1:5173", "http://localhost:5173")


@dataclass(frozen=True)
class Settings:
    """Runtime settings for the disaster relief backend."""

    app_name: str = "agents"
    db_path: str = os.getenv(
        "RELIEF_DB_PATH",
        str(Path(__file__).resolve().parent.parent / "relief_state.db"),
    )
    default_risk_threshold: float = float(
        os.getenv("SKEPTIC_RISK_THRESHOLD", "0.65")
    )
    gemini_model: str = (
        os.getenv("GEMINI_MODEL") or os.getenv("ADK_MODEL") or "gemini-2.5-flash"
    )
    adk_model: str = (
        os.getenv("GEMINI_MODEL") or os.getenv("ADK_MODEL") or "gemini-2.5-flash"
    )
    gemini_timeout_seconds: float = float(
        os.getenv("GEMINI_TIMEOUT_SECONDS", "15.0")
    )
    enable_llm_rationale: bool = (
        os.getenv("ENABLE_LLM_RATIONALE", "false").lower() == "true"
        and bool(os.getenv("GOOGLE_API_KEY"))
    )
    weather_cache_ttl_seconds: int = int(
        os.getenv("WEATHER_CACHE_TTL_SECONDS", str(30 * 60))
    )
    route_cache_ttl_seconds: int = int(
        os.getenv("ROUTE_CACHE_TTL_SECONDS", str(24 * 60 * 60))
    )
    external_http_timeout_seconds: float = float(
        os.getenv("EXTERNAL_HTTP_TIMEOUT_SECONDS", "2.5")
    )
    max_perishable_eta_minutes: float = float(
        os.getenv("MAX_PERISHABLE_ETA_MINUTES", "60.0")
    )
    google_api_key: str | None = os.getenv("GOOGLE_API_KEY") or None
    telegram_bot_token: str | None = os.getenv("TELEGRAM_BOT_TOKEN") or None
    driver_reply_timeout_seconds: float = float(
        os.getenv("DRIVER_REPLY_TIMEOUT_SECONDS", "60.0")
    )
    admin_token: str | None = os.getenv("ADMIN_TOKEN") or None
    cors_origins: tuple[str, ...] = field(default_factory=_parse_cors_origins)


settings = Settings()
