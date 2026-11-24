import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()


def _parse_bool(value: str, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _parse_float(value: str, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_int(value: str, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class Config:
    telegram_bot_token: str
    allowed_user_id: str
    rooter_base_url: str
    dry_run: bool
    # V2 lightweight fulfillment settings
    data_dir: str
    database_url: str
    sessions_dir: str
    max_accounts: int
    website_api_secret: str
    admin_api_secret: str
    voucher_encryption_key: str
    default_margin_percent: float
    catalog_sync_interval_minutes: int
    price_tolerance_inr: float
    strict_topup_manual_review: bool
    api_host: str
    api_port: int

    @property
    def allowed_user_ids(self) -> list[int]:
        return [
            int(uid.strip())
            for uid in self.allowed_user_id.split(",")
            if uid.strip().isdigit()
        ]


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
        raise RuntimeError("ALLOWED_TELEGRAM_USER_ID is missing")

    if not base_url.startswith("https://"):
        raise RuntimeError("ROOTER_BASE_URL must use HTTPS")

    data_dir = os.getenv("DATA_DIR", "./data").strip()
    Path(data_dir).mkdir(parents=True, exist_ok=True)

    sessions_dir = os.getenv(
        "SESSIONS_DIR",
        str(Path(data_dir) / "sessions"),
    ).strip()
    Path(sessions_dir).mkdir(parents=True, exist_ok=True)

    default_db_path = Path(data_dir) / "fulfillment.db"
    database_url = os.getenv(
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{default_db_path.as_posix()}",
    ).strip()

    # Railway PostgreSQL URLs often start with postgres:// or postgresql://
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif database_url.startswith("postgresql://") and "+asyncpg" not in database_url:
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    return Config(
        telegram_bot_token=token,
        allowed_user_id=user_id,
        rooter_base_url=base_url,
        dry_run=_parse_bool(os.getenv("DRY_RUN", "true"), default=True),
        data_dir=data_dir,
        database_url=database_url,
        sessions_dir=sessions_dir,
        max_accounts=max(1, min(10, _parse_int(os.getenv("MAX_ACCOUNTS", "5"), 5))),
        website_api_secret=os.getenv("WEBSITE_API_SECRET", "").strip(),
        admin_api_secret=os.getenv("ADMIN_API_SECRET", "").strip(),
        voucher_encryption_key=os.getenv("VOUCHER_ENCRYPTION_KEY", "").strip(),
        default_margin_percent=max(
            0.0, _parse_float(os.getenv("DEFAULT_MARGIN_PERCENT", "0.0"), 0.0)
        ),
        catalog_sync_interval_minutes=max(
            5, _parse_int(os.getenv("CATALOG_SYNC_INTERVAL_MINUTES", "60"), 60)
        ),
        price_tolerance_inr=max(
            0.0, _parse_float(os.getenv("PRICE_TOLERANCE_INR", "0.5"), 0.5)
        ),
        strict_topup_manual_review=_parse_bool(
            os.getenv("STRICT_TOPUP_MANUAL_REVIEW", "true"), default=True
        ),
        api_host=os.getenv("API_HOST", "0.0.0.0").strip(),
        api_port=_parse_int(os.getenv("PORT", os.getenv("API_PORT", "8000")), 8000),
    )
