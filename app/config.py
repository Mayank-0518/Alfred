"""Settings from environment variables (and .env locally). See .env.example."""

from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # env_ignore_empty: a blank `KEY=` in .env means "use the default", not "parse an empty string".
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)

    app_env: str = "dev"  # dev | prod. Outside prod every call goes to call_test_number.
    public_url: str = "http://localhost:8000"
    database_url: str = "postgresql+asyncpg://planner:planner@localhost:5432/planner"

    @field_validator("database_url")
    @classmethod
    def _asyncpg_driver(cls, v: str) -> str:
        """Hosts like Railway hand out postgres:// or postgresql:// URLs; SQLAlchemy async needs +asyncpg."""
        for prefix in ("postgres://", "postgresql://"):
            if v.startswith(prefix):
                return "postgresql+asyncpg://" + v[len(prefix):]
        return v

    telegram_bot_token: str = ""
    telegram_webhook_secret: str = ""

    sarvam_api_key: str = ""
    sarvam_agent_id: str = ""

    sarvam_voice_api_key: str = ""
    sarvam_org_id: str = ""
    sarvam_workspace_id: str = ""
    sarvam_call_app_id: str = ""
    sarvam_call_app_version: int | None = None
    sarvam_connection_id: str = ""
    sarvam_call_number: str = ""


    calls_enabled: bool = False
    call_user_allowlist: str = ""  # Telegram user IDs, comma separated, or *
    call_test_number: str = ""

    limit_messages: int = 100
    limit_voice_seconds: int = 600
    limit_searches: int = 20
    limit_photos: int = 10
    remind_minutes: int = 30  # reminder this long before a plan item starts
    limit_dubs: int = 3  # Content Studio dubbing costs ₹40 a minute
    limit_calls: int = 0  # calls per user per day; 0 = no per-user cap
    max_concurrent_calls: int = 3
    planner_threads: int = 8
    worker_concurrency: int = 8

    @property
    def is_prod(self) -> bool:
        return self.app_env == "prod"

    def may_call(self, tg_user_id: int) -> bool:
        """Whether this Telegram user is allowed to trigger real calls."""
        allow = self.call_user_allowlist.strip()
        if allow == "*":
            return True
        return str(tg_user_id) in {x.strip() for x in allow.split(",") if x.strip()}


@lru_cache
def get_settings() -> Settings:
    return Settings()
