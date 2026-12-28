"""App settings, read from environment variables.

On Render these are set under the service's Environment tab. Locally you can
put them in a `.env` file (see `.env.example`). Never commit real keys.
"""
import os
import secrets
from pathlib import Path


def _load_dotenv() -> None:
    env = Path(__file__).resolve().parent.parent / ".env"
    if not env.exists():
        return
    for line in env.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()


def _database_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        return "sqlite:///./stockvane-dev.db"
    # Supabase and Render give "postgres://" or "postgresql://"; use the psycopg 3 driver.
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


class Settings:
    def __init__(self) -> None:
        self.database_url = _database_url()
        self.supabase_url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
        self.supabase_key = (os.environ.get("SUPABASE_ANON_KEY") or os.environ.get("SUPABASE_KEY") or "").strip()
        self.site_url = os.environ.get("SITE_URL", "").strip().rstrip("/")
        secret = os.environ.get("SECRET_KEY", "").strip()
        self.is_production = bool(os.environ.get("RENDER")) or os.environ.get("ENV") == "production"
        if not secret:
            if self.is_production:
                raise RuntimeError("SECRET_KEY must be set in production.")
            secret = "dev-only-" + secrets.token_hex(16)
        self.secret_key = secret

    @property
    def auth_mode(self) -> str:
        """'supabase' when keys are set, otherwise a local development login."""
        return "supabase" if self.supabase_url and self.supabase_key else "local"


settings = Settings()
