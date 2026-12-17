"""Application configuration loaded from environment variables.

Centralised here so individual modules can `from src.config import settings`
without each one re-reading os.environ. Every value has a default, so a
missing one does not stop the service: the routes that need it answer 503
(databases) or 500 (keys and secrets), and startup logs an ERROR line that
begins "Startup check:" for each missing key or secret (see main.py). The
health check does not look at configuration.
"""

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Database, runtime read connection.
    # Use the worldcup_reader role in production. Format:
    #   postgresql+asyncpg://user:password@host:port/dbname
    # Left as an empty string by default so endpoints that don't need the DB
    # (e.g. /health, /stats/sample) still work in environments where Postgres
    # is not configured.
    database_url: str = Field(default="", alias="DATABASE_URL")

    # Optional writer connection for the admin-gated /worldcup/ingest and the
    # dashboard's World Cup delete. When set, the worldcup_writer role is
    # carried by a distinct engine so the read-side engine remains
    # SELECT-only at the DB layer regardless of any code-level bug. The
    # World Cup data is a finished archive, so production leaves this unset
    # and sets it only for a planned re-ingest; unset, both routes answer 503.
    worldcup_db_writer_url: str = Field(default="", alias="WORLDCUP_DB_WRITER_URL")

    # Read connection for the stocks schema, uses the stocks_reader role in
    # production. Separate from DATABASE_URL so each schema keeps its own
    # least-privilege login. Falls back to DATABASE_URL (see stocks_reader_url)
    # for single-connection local dev.
    stocks_db_reader_url: str = Field(default="", alias="STOCKS_DB_READER_URL")

    # Optional writer connection used only by the admin-gated /stocks/ingest
    # endpoint. Carries the stocks_writer role on a distinct engine so the
    # read-side engine stays SELECT-only at the DB layer. When unset, ingest
    # returns 503.
    stocks_db_writer_url: str = Field(default="", alias="STOCKS_DB_WRITER_URL")

    # CORS allowlist, comma-separated origins permitted to call the API.
    cors_allowed_origins: str = Field(
        default="http://localhost:4200", alias="CORS_ALLOWED_ORIGINS"
    )

    # Debug toggle: DEBUG=1 (or true/yes/on) turns on debug logging and the
    # interactive docs; unset, empty, 0, false, no and off leave them off.
    debug: bool = Field(default=False, alias="DEBUG")

    @field_validator("debug", mode="before")
    @classmethod
    def _parse_debug(cls, value: object) -> bool:
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() not in {"", "0", "false", "no", "off"}

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_allowed_origins.split(",") if o.strip()]

    @property
    def stocks_reader_url(self) -> str:
        """Reader connection for the stocks schema, falling back to the shared
        DATABASE_URL when a dedicated stocks reader is not configured.
        """
        return self.stocks_db_reader_url or self.database_url


settings = Settings()
