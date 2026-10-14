import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Config:
    telegram_bot_token: str
    allowed_user_id: str  # Multiple IDs ko handle karne ke liye string rakha hai
    rooter_base_url: str
    dry_run: bool


def load_config() -> Config:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    user_id = os.getenv("ALLOWED_TELEGRAM_USER_ID", "").strip()
    base_url = os.getenv(
        "ROOTER_BASE_URL",
        "https://shop.rooter.gg",
    ).strip().rstrip("/")

    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing")

    if not user_id:
        raise RuntimeError(
            "ALLOWED_TELEGRAM_USER_ID is missing"
        )

    if not base_url.startswith("https://"):
        raise RuntimeError("ROOTER_BASE_URL must use HTTPS")

    return Config(
        telegram_bot_token=token,
        allowed_user_id=user_id,
        rooter_base_url=base_url,
        dry_run=os.getenv("DRY_RUN", "true").lower()
        in ("1", "true", "yes"),
    )
