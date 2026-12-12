import json
import logging
import os
from pathlib import Path
from typing import Optional

import httpx
from sqlalchemy import desc, select

from monitor_bot.config import Config, load_config
from monitor_bot.core.account_manager import AccountManager
from monitor_bot.core.catalog_sync import CatalogSyncService
from monitor_bot.core.database import Database, SystemAlert
from monitor_bot.core.order_engine import OrderEngine
from monitor_bot.core.security import SecretCipher, sign_webhook_payload
from monitor_bot.rooter_client import browser_manager, shutdown_browser

logger = logging.getLogger(__name__)


class UnifiedNotifier:
    """
    V3 Multi-Channel Admin Notifier:
      1. Persists every alert into SystemAlert DB table (for Website Admin Panel UI)
      2. Pushes HMAC-SHA256 signed JSON alerts to NestJS ADMIN_ALERT_WEBHOOK_URL (Socket.IO red banners)
      3. Optional Telegram backup bot (graceful no-op when ENABLE_TELEGRAM_BOT=false)
    """

    def __init__(self, config: Config, db: Optional[Database] = None):
        self.config = config
        self.db = db
        self.admin_ids = config.allowed_user_ids
        self.bot = None

        if config.enable_telegram_bot and config.telegram_bot_token:
            try:
                from telegram import Bot
                self.bot = Bot(token=config.telegram_bot_token)
            except Exception as e:
                logger.warning("Telegram Bot init skipped: %s", e)

    async def send_alert(
        self,
        text: str,
        alert_type: str = "SYSTEM",
        severity: str = "WARNING",
        title: Optional[str] = None,
        product_keyword: Optional[str] = None,
        order_id: Optional[str] = None,
        screenshot_path: Optional[str] = None,
    ):
        alert_payload = {
            "alert_type": alert_type,
            "severity": severity,
            "title": (title or alert_type)[:200],
            "message": text,
            "product_keyword": product_keyword,
            "order_id": order_id,
            "has_screenshot": bool(screenshot_path and os.path.exists(screenshot_path)),
        }

        # 1. Persist to SystemAlert table for Website Admin Panel
        if self.db is not None:
            try:
                async with self.db.session_factory() as session:
                    row = SystemAlert(
                        alert_type=alert_type[:48],
                        severity=severity[:16],
                        title=alert_payload["title"],
                        message=text,
                        product_keyword=product_keyword,
                        order_id=order_id,
                        screenshot_path=screenshot_path,
                    )
                    session.add(row)
                    await session.commit()
                    alert_payload["alert_id"] = row.id
            except Exception as e:
                logger.warning("Failed persisting SystemAlert: %s", e)

        # 2. Push real-time signed webhook to NestJS Admin Alert endpoint
        if self.config.admin_alert_webhook_url:
            try:
                raw_body = json.dumps(alert_payload, separators=(",", ":")).encode("utf-8")
                headers = {"Content-Type": "application/json"}
                if self.config.admin_api_secret:
                    headers["X-Admin-Secret"] = self.config.admin_api_secret
                if self.config.effective_webhook_secret:
                    ts, sig = sign_webhook_payload(raw_body, self.config.effective_webhook_secret)
                    headers["X-Webhook-Timestamp"] = ts
                    headers["X-Webhook-Signature"] = sig
                async with httpx.AsyncClient(timeout=8.0) as client:
                    await client.post(
                        self.config.admin_alert_webhook_url,
                        content=raw_body,
                        headers=headers,
                    )
            except Exception as e:
                logger.warning("Admin alert webhook error: %s", e)

        # 3. Optional Telegram backup alert
        if self.bot and self.admin_ids:
            for chat_id in self.admin_ids:
                try:
                    await self.bot.send_message(
                        chat_id=chat_id,
                        text=text,
                        parse_mode="Markdown",
                    )
                except Exception as e:
                    logger.warning("Failed sending Telegram alert to %s: %s", chat_id, e)

    async def send_order_card(self, text: str) -> list[tuple[int, int]]:
        if not self.bot or not self.admin_ids:
            return []
        sent: list[tuple[int, int]] = []
        for chat_id in self.admin_ids:
            try:
                msg = await self.bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode="Markdown",
                )
                sent.append((chat_id, msg.message_id))
            except Exception as e:
                logger.warning("Failed sending order card to %s: %s", chat_id, e)
        return sent

    async def edit_order_card(self, messages: list[tuple[int, int]], text: str):
        if not self.bot:
            return
        for chat_id, message_id in messages:
            try:
                await self.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=text,
                    parse_mode="Markdown",
                )
            except Exception as e:
                if "message is not modified" not in str(e).lower():
                    logger.warning("Failed editing order card %s/%s: %s", chat_id, message_id, e)

    async def send_photo_to_admins(self, photo_path: str, caption: str = ""):
        if not self.bot or not self.admin_ids or not photo_path or not os.path.exists(photo_path):
            return
        for chat_id in self.admin_ids:
            try:
                with open(photo_path, "rb") as photo:
                    await self.bot.send_photo(
                        chat_id=chat_id,
                        photo=photo,
                        caption=caption[:1000],
                        parse_mode="Markdown",
                    )
            except Exception as e:
                logger.warning("Failed sending photo to %s: %s", chat_id, e)

    async def list_alerts(self, unacknowledged_only: bool = False, limit: int = 50) -> list[dict]:
        if self.db is None:
            return []
        async with self.db.session_factory() as session:
            stmt = select(SystemAlert).order_by(desc(SystemAlert.id)).limit(min(200, max(1, limit)))
            if unacknowledged_only:
                stmt = stmt.where(SystemAlert.acknowledged == False)  # noqa: E712
            rows = (await session.execute(stmt)).scalars().all()
            return [
                {
                    "id": r.id,
                    "alert_type": r.alert_type,
                    "severity": r.severity,
                    "title": r.title,
                    "message": r.message,
                    "product_keyword": r.product_keyword,
                    "order_id": r.order_id,
                    "acknowledged": r.acknowledged,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in rows
            ]

    async def acknowledge_alert(self, alert_id: int) -> bool:
        if self.db is None:
            return False
        async with self.db.session_factory() as session:
            row = await session.get(SystemAlert, alert_id)
            if not row:
                return False
            row.acknowledged = True
            await session.commit()
            return True


# Backward-compatible alias
TelegramNotifier = UnifiedNotifier


class RuntimeServices:
    """Shared lightweight service container for FastAPI, Background Workers, and Optional Telegram Bot."""

    def __init__(self, config: Optional[Config] = None):
        self.config = config or load_config()
        browser_manager.configure_idle_timeout(self.config.browser_idle_timeout_seconds)
        self.cipher = SecretCipher(
            key_str=self.config.voucher_encryption_key,
            fallback_key_file=Path(self.config.data_dir) / ".fernet.key",
        )
        self.db = Database(self.config)
        self.notifier = UnifiedNotifier(self.config, self.db)
        self.account_manager = AccountManager(self.db, self.cipher, self.config)
        self.catalog_sync = CatalogSyncService(
            db=self.db,
            account_manager=self.account_manager,
            config=self.config,
            alert_callback=self.notifier.send_alert,
        )
        self.order_engine = OrderEngine(
            db=self.db,
            cipher=self.cipher,
            account_manager=self.account_manager,
            catalog_sync=self.catalog_sync,
            config=self.config,
            notifier=self.notifier,
        )
        self._started = False

    async def start(self):
        if self._started:
            return
        await self.db.init()
        await self.catalog_sync.seed_from_json()
        await self.order_engine.recover_on_startup()
        self.order_engine.start_workers()
        self.catalog_sync.start_background_loop()
        self._started = True
        logger.info(
            "RuntimeServices V3 started (dry_run=%s, telegram=%s, idle_reaper=%ds)",
            self.config.dry_run,
            self.config.enable_telegram_bot,
            self.config.browser_idle_timeout_seconds,
        )

    async def stop(self):
        if not self._started:
            return
        await self.catalog_sync.stop_background_loop()
        await self.order_engine.stop_workers()
        await shutdown_browser()
        await self.db.close()
        self._started = False
        logger.info("RuntimeServices V3 stopped cleanly")


_shared_runtime: Optional[RuntimeServices] = None


def get_runtime(config: Optional[Config] = None) -> RuntimeServices:
    global _shared_runtime
    if _shared_runtime is None:
        _shared_runtime = RuntimeServices(config=config)
    return _shared_runtime
