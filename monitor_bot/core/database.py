import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    event,
    select,
    text,
)
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from monitor_bot.config import Config

logger = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_healthy: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_busy: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    active_order_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    balance: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    reserved_balance: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cooldown_until: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    session_path: Mapped[str] = mapped_column(String(255), nullable=False)
    encrypted_session: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_health_check_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    health_note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    @property
    def available_balance(self) -> float:
        return round(max(0.0, (self.balance or 0.0) - (self.reserved_balance or 0.0)), 2)

    @property
    def is_in_cooldown(self) -> bool:
        if not self.cooldown_until:
            return False
        cd = self.cooldown_until
        if cd.tzinfo is None:
            cd = cd.replace(tzinfo=timezone.utc)
        return cd > utcnow()


class AccountTransaction(Base):
    __tablename__ = "account_transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("accounts.id"), nullable=False, index=True
    )
    order_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    tx_type: Mapped[str] = mapped_column(String(32), nullable=False)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    balance_after: Mapped[float] = mapped_column(Float, nullable=False)
    note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CatalogProduct(Base):
    __tablename__ = "catalog_products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    keyword: Mapped[str] = mapped_column(String(120), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    category: Mapped[str] = mapped_column(String(80), nullable=False)
    allow_custom: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    min_custom: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    max_custom: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    requires_uid: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    uid_label: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    is_topup_mode: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    margin_percent_override: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    ui_drift_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    auto_paused_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_sync_error: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)


class CatalogPack(Base):
    __tablename__ = "catalog_packs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("catalog_products.id", ondelete="CASCADE"), nullable=False, index=True
    )
    label: Mapped[str] = mapped_column(String(180), nullable=False)
    denomination: Mapped[str] = mapped_column(String(120), nullable=False)
    face_value: Mapped[float] = mapped_column(Float, nullable=False)
    rooter_payable_price: Mapped[float] = mapped_column(Float, nullable=False)
    discount_percent: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    in_stock: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    external_order_id: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(32), default="WEBSITE", nullable=False)

    product_keyword: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    product_name: Mapped[str] = mapped_column(String(160), nullable=False)
    pack_label: Mapped[Optional[str]] = mapped_column(String(180), nullable=True)
    requested_value: Mapped[str] = mapped_column(String(64), nullable=False)
    is_custom: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    gaming_uid: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    status: Mapped[str] = mapped_column(String(32), default="PENDING", nullable=False, index=True)
    delivery_type: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    account_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("accounts.id"), nullable=True)

    rooter_payable_price: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    margin_percent: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    customer_price: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    net_profit: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    encrypted_code: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    encrypted_pin: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    provider_order_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    error_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    screenshot_path: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    callback_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    webhook_delivered: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    telegram_chat_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    telegram_message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    duration_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class OrderEvent(Base):
    __tablename__ = "order_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event_type: Mapped[str] = mapped_column(String(48), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SyncRun(Base):
    __tablename__ = "sync_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="RUNNING", nullable=False)
    products_total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    products_synced: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    products_failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class SystemAlert(Base):
    """Persisted alerts (UI_DRIFT, ACCOUNTS_EXHAUSTED, MANUAL_REVIEW, CRASH_RECOVERY) for Website Admin Panel."""
    __tablename__ = "system_alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    alert_type: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    severity: Mapped[str] = mapped_column(String(16), default="WARNING", nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    product_keyword: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    order_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    screenshot_path: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    acknowledged: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class Database:
    """Lightweight async database wrapper supporting both SQLite (WAL) and PostgreSQL."""

    def __init__(self, config: Config):
        self.config = config
        self.is_sqlite = config.database_url.startswith("sqlite")

        engine_kwargs = {"echo": False, "future": True}
        if self.is_sqlite:
            engine_kwargs["connect_args"] = {"timeout": 30}
        else:
            engine_kwargs["pool_pre_ping"] = True
            engine_kwargs["pool_size"] = 10
            engine_kwargs["max_overflow"] = 10

        self.engine: AsyncEngine = create_async_engine(config.database_url, **engine_kwargs)

        if self.is_sqlite:
            @event.listens_for(self.engine.sync_engine, "connect")
            def _set_sqlite_pragmas(dbapi_connection, _connection_record):
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA journal_mode=WAL;")
                cursor.execute("PRAGMA synchronous=NORMAL;")
                cursor.execute("PRAGMA foreign_keys=ON;")
                cursor.execute("PRAGMA busy_timeout=15000;")
                cursor.close()

        self.session_factory = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )

    async def init(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            if self.is_sqlite:
                await self._ensure_sqlite_v3_columns(conn)
            else:
                await self._ensure_postgres_v3_columns(conn)

        await self._seed_defaults()
        logger.info("Database initialized (%s)", "SQLite WAL" if self.is_sqlite else "PostgreSQL")

    async def _ensure_sqlite_v3_columns(self, conn):
        """Idempotent auto-migration for existing SQLite databases."""
        migrations = [
            ("accounts", "consecutive_failures", "INTEGER NOT NULL DEFAULT 0"),
            ("accounts", "cooldown_until", "DATETIME"),
            ("catalog_products", "ui_drift_count", "INTEGER NOT NULL DEFAULT 0"),
            ("catalog_products", "auto_paused_reason", "VARCHAR(255)"),
            ("orders", "webhook_delivered", "BOOLEAN NOT NULL DEFAULT 0"),
        ]
        for table, col, ddl in migrations:
            res = await conn.execute(text(f"PRAGMA table_info({table})"))
            existing_cols = {row[1] for row in res.fetchall()}
            if col not in existing_cols:
                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
                logger.info("Auto-migrated SQLite column %s.%s", table, col)

    async def _ensure_postgres_v3_columns(self, conn):
        """Idempotent auto-migration when running against PostgreSQL."""
        statements = [
            "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS consecutive_failures INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS cooldown_until TIMESTAMPTZ",
            "ALTER TABLE catalog_products ADD COLUMN IF NOT EXISTS ui_drift_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE catalog_products ADD COLUMN IF NOT EXISTS auto_paused_reason VARCHAR(255)",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS webhook_delivered BOOLEAN NOT NULL DEFAULT FALSE",
        ]
        for stmt in statements:
            await conn.execute(text(stmt))

    async def _seed_defaults(self):
        sessions_dir = Path(self.config.sessions_dir)
        sessions_dir.mkdir(parents=True, exist_ok=True)

        async with self.session_factory() as session:
            margin_row = await session.get(AppSetting, "global_margin_percent")
            if margin_row is None:
                session.add(
                    AppSetting(
                        key="global_margin_percent",
                        value=str(self.config.default_margin_percent),
                    )
                )

            paused_row = await session.get(AppSetting, "purchases_paused")
            if paused_row is None:
                session.add(AppSetting(key="purchases_paused", value="false"))

            paused_reason = await session.get(AppSetting, "purchases_paused_reason")
            if paused_reason is None:
                session.add(AppSetting(key="purchases_paused_reason", value=""))

            existing = (await session.execute(select(Account.id))).scalars().all()
            existing_ids = set(existing)
            for acc_id in range(1, self.config.max_accounts + 1):
                if acc_id not in existing_ids:
                    label = (
                        f"Account #{acc_id} (Reserve)"
                        if acc_id == self.config.max_accounts and self.config.max_accounts >= 5
                        else f"Account #{acc_id}"
                    )
                    session.add(
                        Account(
                            id=acc_id,
                            name=label,
                            priority=acc_id,
                            is_active=True,
                            is_healthy=False,
                            is_busy=False,
                            balance=0.0,
                            reserved_balance=0.0,
                            consecutive_failures=0,
                            session_path=str(sessions_dir / f"account_{acc_id}_session.json"),
                            health_note="Not logged in yet",
                        )
                    )

            await session.commit()

    async def close(self):
        await self.engine.dispose()
