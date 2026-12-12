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
    # Existing core fields (kept in exact order for backward compatibility with tests)
    telegram_bot_token: str
    allowed_user_id: str
    rooter_base_url: str
    dry_run: bool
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
    # V3 self-hosted, security & self-healing fields (with safe defaults)
    enable_telegram_bot: bool = False
    webhook_signing_secret: str = ""
    allowed_webhook_hosts: tuple[str, ...] = ()
    admin_alert_webhook_url: str = ""
    browser_idle_timeout_seconds: int = 120
    screenshot_ttl_hours: int = 72
    ui_drift_alert_threshold: int = 2
    account_cooldown_seconds: int = 120
    account_max_consecutive_failures: int = 3

    @property
    def allowed_user_ids(self) -> list[int]:
        return [
            int(uid.strip())
            for uid in self.allowed_user_id.split(",")
            if uid.strip().isdigit()
        ]

    @property
    def effective_webhook_secret(self) -> str:
        return self.webhook_signing_secret or self.website_api_secret


def load_config() -> Config:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    user_id = os.getenv("ALLOWED_TELEGRAM_USER_ID", "").strip()
    tg_flag_raw = os.getenv("ENABLE_TELEGRAM_BOT", "").strip()

    if tg_flag_raw == "":
        # Auto-enable Telegram only if both token & allowed user ID are provided
        enable_tg = bool(token and user_id)
    else:
        enable_tg = _parse_bool(tg_flag_raw, default=False)
        if enable_tg and (not token or not user_id):
            raise RuntimeError(
                "ENABLE_TELEGRAM_BOT=true requires TELEGRAM_BOT_TOKEN and ALLOWED_TELEGRAM_USER_ID"
            )

    base_url = os.getenv(
        "ROOTER_BASE_URL",
        "https://shop.rooter.gg",
    ).strip().rstrip("/")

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

    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif database_url.startswith("postgresql://") and "+asyncpg" not in database_url:
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    allowed_hosts_raw = os.getenv("ALLOWED_WEBHOOK_HOSTS", "").strip()
    allowed_hosts = tuple(
        h.strip().lower() for h in allowed_hosts_raw.split(",") if h.strip()
    )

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
            0.0, _parse_float(os.getenv("DEFAULT_MARGIN_PERCENT", "1.0"), 1.0)
        ),
        catalog_sync_interval_minutes=max(
            5, _parse_int(os.getenv("CATALOG_SYNC_INTERVAL_MINUTES", "30"), 30)
        ),
        price_tolerance_inr=max(
            0.0, _parse_float(os.getenv("PRICE_TOLERANCE_INR", "2.0"), 2.0)
        ),
        strict_topup_manual_review=_parse_bool(
            os.getenv("STRICT_TOPUP_MANUAL_REVIEW", "false"), default=False
        ),
        api_host=os.getenv("API_HOST", "0.0.0.0").strip(),
        api_port=_parse_int(os.getenv("PORT", os.getenv("API_PORT", "8000")), 8000),
        enable_telegram_bot=enable_tg,
        webhook_signing_secret=os.getenv("WEBHOOK_SIGNING_SECRET", "").strip(),
        allowed_webhook_hosts=allowed_hosts,
        admin_alert_webhook_url=os.getenv("ADMIN_ALERT_WEBHOOK_URL", "").strip(),
        browser_idle_timeout_seconds=max(
            30, _parse_int(os.getenv("BROWSER_IDLE_TIMEOUT_SECONDS", "120"), 120)
        ),
        screenshot_ttl_hours=max(
            1, _parse_int(os.getenv("SCREENSHOT_TTL_HOURS", "72"), 72)
        ),
        ui_drift_alert_threshold=max(
            1, _parse_int(os.getenv("UI_DRIFT_ALERT_THRESHOLD", "2"), 2)
        ),
        account_cooldown_seconds=max(
            15, _parse_int(os.getenv("ACCOUNT_COOLDOWN_SECONDS", "120"), 120)
        ),
        account_max_consecutive_failures=max(
            1, _parse_int(os.getenv("ACCOUNT_MAX_CONSECUTIVE_FAILURES", "3"), 3)
        ),
    )
