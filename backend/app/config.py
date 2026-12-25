"""Application configuration loaded from environment variables."""

from __future__ import annotations
import logging
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from pydantic import model_validator
from pydantic_settings import BaseSettings
from sqlalchemy.engine import make_url
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)


_BACKEND_DIR = Path(__file__).resolve().parent.parent
_DEFAULT_DB_PATH = (_BACKEND_DIR / "meeting_intelligence.db").as_posix()


def _clean_db_url(raw: str) -> str:
    val = raw.strip().strip('"').strip("'")
    if val.startswith("DATABASE_URL="):
        val = val[len("DATABASE_URL="):].strip().strip('"').strip("'")
    elif val.startswith("DATABASE_URL_SYNC="):
        val = val[len("DATABASE_URL_SYNC="):].strip().strip('"').strip("'")
    if val.startswith("psql "):
        val = val[5:].strip().strip('"').strip("'")
    return val


def _encode_userinfo_password(url: str) -> str:
    """Percent-encode special chars in userinfo password when unencoded @/#/etc. break URL parsing."""
    if "://" not in url or "@" not in url:
        return url
    scheme, rest = url.split("://", 1)
    # Split authority from path/query
    slash_idx = rest.find("/")
    authority = rest if slash_idx == -1 else rest[:slash_idx]
    suffix = "" if slash_idx == -1 else rest[slash_idx:]
    if "@" not in authority or ":" not in authority:
        return url
    userinfo, hostport = authority.rsplit("@", 1)
    user, password = userinfo.split(":", 1)
    return f"{scheme}://{quote(user, safe='')}:{quote(password, safe='')}@{hostport}{suffix}"


class Settings(BaseSettings):
    # ── Database ──────────────────────────────────────────────
    # Default to SQLite for development without Docker.
    # Set DATABASE_URL in .env to use PostgreSQL in production.
    database_url: str = f"sqlite+aiosqlite:///{_DEFAULT_DB_PATH}"
    database_url_sync: str = f"sqlite:///{_DEFAULT_DB_PATH}"

    # ── Hindsight (Vectorize) ─────────────────────────────────
    hindsight_api_key: str = ""
    hindsight_base_url: str = "https://api.hindsight.vectorize.io"
    hindsight_memory_bank_id: str = "meeting-intelligence"

    # ── LLM ───────────────────────────────────────────────────
    groq_api_key: str = ""
    llm_model: str = "qwen/qwen3.8-27b"
    llm_provider: str = "groq"  # groq | openai | mock

    openai_api_key: str = ""
    openai_base_url: str = ""

    # ── App ───────────────────────────────────────────────────
    app_env: str = "development"
    app_port: int = 8000
    cors_origins: str = "http://localhost:3000,http://localhost:3005,http://127.0.0.1:3000,http://127.0.0.1:3005"
    cors_origin_regex: str = r"^https://([a-zA-Z0-9-]+\.)+vercel\.app$"

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}

    def get_cors_origins(self) -> list[str]:
        """Return normalized list of allowed CORS origins."""
        return [
            origin.strip().rstrip("/")
            for origin in self.cors_origins.split(",")
            if origin.strip()
        ]

    @model_validator(mode="after")
    def _normalize_database_urls(self) -> Settings:
        self.database_url = _clean_db_url(self.database_url)
        self.database_url_sync = _clean_db_url(self.database_url_sync)

        if not self.database_url:
            self.database_url = f"sqlite+aiosqlite:///{_DEFAULT_DB_PATH}"
        if not self.database_url_sync:
            self.database_url_sync = f"sqlite:///{_DEFAULT_DB_PATH}"

        if self.database_url.startswith("postgres://"):
            self.database_url = "postgresql+asyncpg://" + self.database_url[len("postgres://"):]
        elif self.database_url.startswith("postgresql://"):
            self.database_url = "postgresql+asyncpg://" + self.database_url[len("postgresql://"):]

        if "://" in self.database_url and not self.database_url.startswith("sqlite"):
            scheme, rest = self.database_url.split("://", 1)
            authority = rest.split("/", 1)[0].split("?", 1)[0]
            if authority.count("@") > 1 or "#" in authority:
                self.database_url = _encode_userinfo_password(self.database_url)

        if self.database_url.startswith("postgresql+asyncpg://") and "sslmode=" in self.database_url:
            parts = urlsplit(self.database_url)
            q = [(("ssl" if k == "sslmode" else k), v) for k, v in parse_qsl(parts.query, keep_blank_values=True)]
            self.database_url = urlunsplit(parts._replace(query=urlencode(q)))

        if self.database_url_sync.startswith("postgres://"):
            self.database_url_sync = "postgresql://" + self.database_url_sync[len("postgres://"):]

        prefix = "sqlite+aiosqlite:///"
        if self.database_url.startswith(prefix):
            path_part = self.database_url[len(prefix):]
            if not Path(path_part).is_absolute() and not (len(path_part) > 2 and path_part[1] == ":"):
                clean_path = path_part.lstrip("./").lstrip(".\\")
                abs_path = (_BACKEND_DIR / clean_path).resolve().as_posix()
                self.database_url = f"{prefix}{abs_path}"

        sync_prefix = "sqlite:///"
        if self.database_url_sync.startswith(sync_prefix):
            path_part = self.database_url_sync[len(sync_prefix):]
            if not Path(path_part).is_absolute() and not (len(path_part) > 2 and path_part[1] == ":"):
                clean_path = path_part.lstrip("./").lstrip(".\\")
                abs_path = (_BACKEND_DIR / clean_path).resolve().as_posix()
                self.database_url_sync = f"{sync_prefix}{abs_path}"

        # Validate SQLAlchemy parseability without leaking credentials
        try:
            make_url(self.database_url)
        except Exception:
            encoded = _encode_userinfo_password(self.database_url)
            try:
                make_url(encoded)
                self.database_url = encoded
            except Exception:
                scheme_hint = self.database_url.split("://", 1)[0] if "://" in self.database_url else "no-scheme"
                has_env_file = (_BACKEND_DIR / ".env").exists() or Path(".env").exists()
                logger.warning(
                    "Invalid DATABASE_URL (scheme=%s, len=%d, env_file_present=%s); "
                    "falling back to local SQLite. Check Environment Groups and Secret Files.",
                    scheme_hint[:20],
                    len(self.database_url),
                    has_env_file,
                )
                self.database_url = f"sqlite+aiosqlite:///{_DEFAULT_DB_PATH}"

        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
