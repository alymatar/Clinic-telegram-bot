import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(override=True)

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _database_path(environment_name: str, default_name: str) -> Path:
    configured = os.getenv(environment_name, "").strip()
    path = Path(configured).expanduser() if configured else PROJECT_ROOT / default_name
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


CLINIC_DATABASE_PATH = _database_path("CLINIC_DATABASE_PATH", "clinic.sqlite3")
CONVERSATION_DATABASE_PATH = _database_path(
    "CONVERSATION_DATABASE_PATH", "conversations.sqlite3"
)
