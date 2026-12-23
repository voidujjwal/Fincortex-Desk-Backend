from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


BACKEND_ROOT = Path(__file__).resolve().parent.parent.parent
PROJECT_ROOT = BACKEND_ROOT.parent


class Settings(BaseSettings):
    # Supabase
    supabase_url: str
    supabase_anon_key: str
    supabase_service_role_key: str

    # Server
    host: str = "0.0.0.0"
    port: int = 8000
    workers: int = 1
    log_level: str = "INFO"

    # Runs
    # Longest a run may take before it is stopped (the slowest deep runs take
    # about 9 minutes).
    analysis_timeout_seconds: int = 900
    # Graph runs at once in this process; more wait in line.
    max_concurrent_runs: int = 2
    # Runs one user may have waiting or running at the same time.
    max_active_runs_per_user: int = 1

    # Local development only: treat requests with a missing or invalid token
    # as the built-in dev user. Never enable this on a reachable server.
    auth_dev_bypass: bool = False

    # Daily limit
    free_daily_limit: int = 4

    # Personalized news feed
    news_refresh_interval_hours: int = 4
    # A user can force a fresh fetch at most this often; sooner requests are
    # served from the cache.
    news_manual_refresh_seconds: int = 300
    # Tickers fetched at once by the background refresh.
    news_fetch_concurrency: int = 4

    # Self-learning: score each completed call after a holding period, have the
    # deciding agents review it, and recall those lessons in later runs.
    learning_enabled: bool = True
    # Trading days between the analysis date and the price the call is judged on.
    learning_holding_days: int = 20
    # How often the background job looks for calls that are ready to score.
    learning_interval_hours: int = 6
    # Calls scored per pass; each one costs five model calls.
    learning_batch_size: int = 5
    # Model that writes the reviews. Empty: the quick model the run itself used.
    learning_model: str = ""
    # Newest lessons per user loaded into a run (recall picks the closest two
    # per agent from these).
    learning_recall_limit: int = 200
    # A call that fails to score this many times is marked 'error' and skipped.
    learning_max_attempts: int = 3

    # CORS: comma-separated browser origins allowed to call the API, e.g.
    # "https://app.example.com,http://localhost:3000". "*" allows any origin.
    cors_origins_str: str = Field(
        default="http://localhost:3000,http://127.0.0.1:3000",
        validation_alias=AliasChoices("CORS_ORIGINS", "CORS_ORIGINS_STR"),
    )

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.cors_origins_str.split(",") if o.strip()]

    model_config = SettingsConfigDict(
        # backend/.env wins over the repository-level .env.
        env_file=(PROJECT_ROOT / ".env", BACKEND_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()