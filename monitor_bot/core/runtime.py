import logging
import os
from pathlib import Path
from typing import Optional

from telegram import Bot

from monitor_bot.config import Config, load_config
from monitor_bot.core.account_manager import AccountManager
from monitor_bot.core.catalog_sync import CatalogSyncService
from monitor_bot.core.database import Database
from monitor_bot.core.order_engine import OrderEngine
from monitor_bot.core.security import SecretCipher
from monitor_bot.rooter_client import shutdown_browser

logger = logging.getLogger(__name__)


class TelegramNotifier:
    """Lightweight Telegram alert & live-updating order card sender."""

    def __init__(self, config: Config):
        self.config = config
        self.bot = Bot(token=config.telegram_bot_token)
        self.admin_ids = config.allowed_user_ids

    async def send_alert(self, text: str):
        for chat_id in self.admin_ids:
            try:
                await self.bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode="Markdown",
                )
            except Exception as e:
                logger.warning("Failed sending alert to %s: %s", chat_id, e)

    async def send_order_card(self, text: str) -> list[tuple[int, int]]:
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
        if not photo_path or not os.path.exists(photo_path):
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


class RuntimeServices:
    """Shared lightweight service container for FastAPI, Background Workers, and Telegram Bot."""

    def __init__(self, config: Optional[Config] = None):
        self.config = config or load_config()
        self.cipher = SecretCipher(
            key_str=self.config.voucher_encryption_key,
            fallback_key_file=Path(self.config.data_dir) / ".fernet.key",
        )
        self.db = Database(self.config)
        self.notifier = TelegramNotifier(self.config)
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
        logger.info("RuntimeServices started (dry_run=%s)", self.config.dry_run)

    async def stop(self):
        if not self._started:
            return
        await self.catalog_sync.stop_background_loop()
        await self.order_engine.stop_workers()
        await shutdown_browser()
        await self.db.close()
        self._started = False
        logger.info("RuntimeServices stopped cleanly")


_shared_runtime: Optional[RuntimeServices] = None


def get_runtime(config: Optional[Config] = None) -> RuntimeServices:
    global _shared_runtime
    if _shared_runtime is None:
        _shared_runtime = RuntimeServices(config=config)
    return _shared_runtime
