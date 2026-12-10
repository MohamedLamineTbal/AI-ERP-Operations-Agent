"""Application configuration loaded from environment variables."""

import os
import stat
import sys
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent


def env_file_warning(path: Path) -> Optional[str]:
    """A warning when other accounts can read the secrets file, as ssh does for keys."""
    if not path.exists() or not stat.S_IMODE(path.stat().st_mode) & 0o077:
        return None
    return f"{path.name} is readable by other users; run: chmod 600 {path}"


ENV_WARNING = env_file_warning(BASE_DIR / ".env")
if ENV_WARNING:
    print(f"Warning: {ENV_WARNING}", file=sys.stderr)
load_dotenv(BASE_DIR / ".env")

DATABASE_URL = os.getenv("DATABASE_URL")
DATABASE_ADMIN_URL = os.getenv("DATABASE_ADMIN_URL")
READONLY_DATABASE_URL = os.getenv("READONLY_DATABASE_URL")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
OUTCOME_LOG_FILE = Path(os.getenv("ERP_AGENT_LOG") or BASE_DIR / "erp_agent.log")
# Host names the web server answers to besides 127.0.0.1 and localhost, comma-separated.
EXTRA_HOSTS = tuple(
    host.strip() for host in os.getenv("ERP_ALLOWED_HOSTS", "").split(",") if host.strip()
)

if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL is not set. Copy .env.example to .env and add the URL "
        "of the login the app runs as; seed.py creates that login."
    )
if not READONLY_DATABASE_URL:
    raise RuntimeError(
        "READONLY_DATABASE_URL is not set. Add the URL of the login that "
        "model-generated SQL runs as to .env; seed.py creates that login."
    )
