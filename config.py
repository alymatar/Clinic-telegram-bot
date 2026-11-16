import os
from dotenv import load_dotenv

load_dotenv(override=True)


def load_config():
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    document_path = os.getenv("DOCUMENT_PATH", "").strip()
    database_url = os.getenv("DATABASE_URL", "").strip()

    if not bot_token:
        raise ValueError("TELEGRAM_BOT_TOKEN is required")

    if not document_path:
        raise ValueError("DOCUMENT_PATH is required")

    if not database_url.startswith(("postgresql://", "postgresql+psycopg://")):
        raise ValueError("DATABASE_URL must be configured for PostgreSQL")

    return {
        "bot_token": bot_token,
        "document_path": document_path,
    }


if __name__ == "__main__":
    config = load_config()
    print("Configuration loaded for private-chat patient access")
