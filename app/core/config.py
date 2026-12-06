"""Application settings, loaded from environment variables / .env."""

from decimal import Decimal
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Application -------------------------------------------------------
    app_name: str = "WarrantyLens"
    app_env: str = Field(default="development", description="development | staging | production")
    log_level: str = "INFO"
    api_prefix: str = "/api/v1"
    cors_origins: list[str] = ["*"]

    # --- Database ----------------------------------------------------------
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/warrantylens"
    database_echo: bool = False
    database_pool_size: int = 10
    database_max_overflow: int = 20

    # --- Gemini ------------------------------------------------------------
    # "api_key" = Google AI Studio key; "vertex" = Vertex AI on a Google Cloud project (billed to its billing account,
    # authenticated with Application Default Credentials: `gcloud auth application-default login` or a service account).
    gemini_backend: str = "api_key"
    gemini_api_key: str | None = None
    google_cloud_project: str | None = None
    google_cloud_location: str = "global"  # text + TTS models
    google_cloud_live_location: str = "asia-south1"  # Live API needs a regional endpoint; Mumbai is closest to users
    gemini_live_model: str = "gemini-2.5-flash-native-audio-preview-09-2025"
    gemini_text_model: str = "gemini-2.5-flash"
    gemini_tts_model: str = "gemini-2.5-flash-preview-tts"  # used by evals to synthesise test speech
    gemini_voice_name: str = "Kore"
    # Cost estimation (USD per 1M tokens, per modality). PLACEHOLDERS: set from Google's current
    # Gemini Live pricing page for the model you use before quoting cost numbers.
    gemini_text_input_cost_per_mtok: Decimal = Decimal("0.50")
    gemini_audio_input_cost_per_mtok: Decimal = Decimal("3.00")
    gemini_text_output_cost_per_mtok: Decimal = Decimal("2.00")
    gemini_audio_output_cost_per_mtok: Decimal = Decimal("12.00")
    usd_to_inr: Decimal = Decimal("84.0")
    # Recovery agent (gemini_text_model). USD per 1M tokens; update from the Vertex AI pricing page.
    gemini_flash_input_cost_per_mtok: Decimal = Decimal("0.30")
    gemini_flash_output_cost_per_mtok: Decimal = Decimal("2.50")
    # "gemini" = Gemini decides the path with tools; "rules" = deterministic planner (tests, offline demo).
    recovery_planner: str = "gemini"
    recovery_max_model_calls: int = 10
    recovery_thinking_level: str | None = "low"  # low thinking keeps each step fast; tools do the exact work
    # Run the recovery agent automatically after a claim is filed (voice hand-off).
    recovery_auto_run: bool = True

    # --- Business rules ----------------------------------------------------
    currency: str = "INR"
    workshop_labour_rate_per_hour: Decimal = Decimal("1000.00")
    high_value_claim_threshold: Decimal = Decimal("25000.00")
    low_confidence_threshold: float = 0.6
    # ROI assumptions (replace with pilot workshop data). Defaults for cost/time come from the eval benchmark.
    roi_manual_minutes_per_claim: float = 18.0  # job card + OEM portal entry + supplier claim paperwork
    roi_staff_cost_per_hour_inr: float = 300.0
    roi_infra_cost_per_month_inr: float = 2500.0  # Cloud Run + Cloud SQL (small)
    roi_recovery_capture_uplift: float = 0.3  # share of recoverable value workshops miss today without batch tracing
    roi_default_gemini_cost_per_claim_inr: float = 1.4  # measured in evals (gemini-3.8-live list prices)
    roi_default_seconds_per_claim: float = 30.0  # measured in evals
    voice_session_max_seconds: int = 300  # hard cap per voice session (cost control)
    seed_on_startup: bool = False  # seed demo data on first start when the database is empty (Cloud Run)
    claim_void_window_minutes: int = 30  # mechanic can undo a filed claim by voice within this window
    duplicate_window_days: int = 90
    max_plausible_odometer_jump_km: int = 60000

    # --- Security ----------------------------------------------------------
    # Signs login tokens. Set AUTH_SECRET in production; locally a key is derived from DATABASE_URL.
    auth_secret: str | None = None

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()


def gemini_configured(settings: "Settings") -> bool:
    if settings.gemini_backend == "vertex":
        return bool(settings.google_cloud_project)
    return bool(settings.gemini_api_key)


def make_genai_client(settings: "Settings", live: bool = False):
    """Single place that builds the google-genai client for either backend (live=True for the Live API)."""
    from google import genai

    if settings.gemini_backend == "vertex":
        return genai.Client(vertexai=True, project=settings.google_cloud_project, location=settings.google_cloud_live_location if live else settings.google_cloud_location)
    return genai.Client(api_key=settings.gemini_api_key)
