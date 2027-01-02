"""Application configuration, loaded from environment variables or a .env file."""
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    """Application settings loaded from environment variables or .env file."""

    # Application settings
    log_level: str = "INFO"
    app_port: int = 5003

    # File management
    upload_folder: str = "uploads"
    processed_folder: str = "processed"
    max_upload_bytes: int = 50 * 1024 * 1024

    # Retention cleanup
    file_retention_days: float = 7.0
    cleanup_interval_hours: float = 6.0
    job_grace_period_minutes: float = 15.0

    # Persistence
    database_path: str = "data/glossary.db"

    # Translation settings
    libretranslate_url: str = "http://libretranslate:5000/translate"
    libretranslate_languages_url: str = "http://libretranslate:5000/languages"
    default_target_language: str = "da"
    glossary_enabled: bool = True
    # Per-segment work bounds (#184). A segment over either cap fails the job
    # with a clear error rather than doing unbounded work on the event loop.
    max_segment_chars: int = 50_000
    max_placeholders_per_segment: int = 1_000

    # HTTP client settings
    http_timeout: float = 30.0
    http_connect_timeout: float = 10.0
    max_retries: int = 3
    max_connections: int = 10
    max_keepalive_connections: int = 5

    # Rate limiting (see middleware.py)
    rate_limit_enabled: bool = True
    rate_limit_default: str = "120/minute"
    rate_limit_upload: str = "5/minute"
    rate_limit_storage_uri: str = "memory://"
    # Deprecated and ignored (issue #187): it trusted the client-supplied
    # leftmost X-Forwarded-For entry. uvicorn now resolves the client from
    # trusted proxies only -- configure FORWARDED_ALLOW_IPS instead. Kept so an
    # existing .env still loads and install_middleware() can warn about it.
    rate_limit_trust_forwarded_for: bool = False

    # History session cookie. Secure follows the resolved request scheme
    # (https behind a proxy listed in FORWARDED_ALLOW_IPS); true forces it on.
    cookie_secure: bool = False

    # Request and work limits (issue #186). Body caps are enforced on the raw
    # ASGI stream by body_limit.py, before any multipart parsing.
    max_request_body_bytes: int = 64 * 1024  # any route without its own cap
    max_glossary_import_bytes: int = 2 * 1024 * 1024
    max_glossary_import_rows: int = 5000
    max_glossary_terms: int = 5000  # per target language
    max_glossary_term_length: int = 200  # characters, source and target
    max_trans_units_per_job: int = 20000
    max_concurrent_jobs: int = 4

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

# Load settings once at import time
settings = Settings()
