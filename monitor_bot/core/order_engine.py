import asyncio
import inspect
import json
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, Any

import httpx
from sqlalchemy import desc, func, select
from sqlalchemy.exc import IntegrityError

from monitor_bot.config import Config
from monitor_bot.core.account_manager import AccountManager
from monitor_bot.core.catalog_sync import CatalogSyncService
from monitor_bot.core.database import Database, Order, OrderEvent, utcnow
from monitor_bot.core.pricing import calculate_net_profit
from monitor_bot.core.security import SecretCipher, sign_webhook_payload, validate_webhook_url
from monitor_bot.rooter_client import purchase_product

logger = logging.getLogger(__name__)


async def _send_notifier_alert(notifier, text: str, **meta: Any):
    """Calls V3 structured UnifiedNotifier.send_alert with metadata, falling back cleanly to 1-arg V2/test notifiers."""
    if not notifier or not hasattr(notifier, "send_alert"):
        return
    fn = notifier.send_alert
    try:
        sig = inspect.signature(fn)
        accepts_kwargs = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if accepts_kwargs:
            await fn(text, **meta)
            return
        supported = {k: v for k, v in meta.items() if k in sig.parameters}
        if supported:
            await fn(text, **supported)
            return
    except (TypeError, ValueError):
        pass
    await fn(text)


class OrderEngine:
    """
    Production V3 Fulfillment Engine:
    - Race-proof idempotency (handles concurrent duplicate IntegrityError safely)
    - Up to 5 simultaneous purchases (1 active order per Rooter account)
    - HMAC-SHA256 signed webhooks with exponential backoff retries (1s, 3s, 8s) + SSRF validation
    - Exact Decimal profit math + automatic ledger refund on MANUAL_REVIEW -> FAILED
    - Automatic UI Drift escalation & Crash/Restart Recovery without duplicate spend
    - Live-updating Telegram Order Card (when optional Telegram backup bot is enabled)
    """

    def __init__(
        self,
        db: Database,
        cipher: SecretCipher,
        account_manager: AccountManager,
        catalog_sync: CatalogSyncService,
        config: Config,
        notifier,
    ):
        self.db = db
        self.cipher = cipher
        self.account_manager = account_manager
        self.catalog_sync = catalog_sync
        self.config = config
        self.notifier = notifier

        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._workers: list[asyncio.Task] = []
        self._stop_event = asyncio.Event()
        self._order_tg_messages: dict[str, list[tuple[int, int]]] = {}
        self._exchange_received_orders: set[str] = set()

    async def recover_on_startup(self):
        """Safely recovers state after crash/restart without duplicating purchases."""
        await self.account_manager.restore_sessions_from_db()
        cleared_accounts = await self.account_manager.reset_stale_busy_flags()

        moved_to_review: list[str] = []
        requeued: list[str] = []

        async with self.db.session_factory() as session:
            # Orders that were mid-checkout during crash MUST NOT be auto-retried
            in_flight = (
                await session.execute(
                    select(Order).where(Order.status.in_(["ALLOCATED", "PROCESSING"]))
                )
            ).scalars().all()

            for ord_row in in_flight:
                ord_row.status = "MANUAL_REVIEW"
                ord_row.error_code = "RESTART_RECOVERY_REVIEW"
                ord_row.error_message = (
                    "Server restarted while purchase was in progress. "
                    "Moved to MANUAL_REVIEW to prevent duplicate spend."
                )
                session.add(
                    OrderEvent(
                        order_id=ord_row.id,
                        event_type="CRASH_RECOVERY",
                        message=ord_row.error_message,
                    )
                )
                moved_to_review.append(ord_row.external_order_id)

            # Orders that were strictly queued (never started checkout) can safely resume
            queued = (
                await session.execute(
                    select(Order)
                    .where(Order.status == "PENDING")
                    .order_by(Order.created_at.asc())
                )
            ).scalars().all()

            for ord_row in queued:
                requeued.append(ord_row.id)

            await session.commit()

        for oid in requeued:
            await self._queue.put(oid)

        if moved_to_review:
            await _send_notifier_alert(
                self.notifier,
                "⚠️ **Server Restart Recovery Alert**\n"
                "Ye orders checkout ke beech server restart hone ki wajah se "
                "`MANUAL_REVIEW` mein daal diye gaye hain (duplicate purchase prevent karne ke liye):\n"
                + "\n".join(f"• `{ext_id}`" for ext_id in moved_to_review),
                alert_type="CRASH_RECOVERY",
                severity="CRITICAL",
                title="Server Restart Recovery — Manual Review Required",
            )

        logger.info(
            "Startup recovery complete: cleared_locks=%d, manual_review=%d, requeued=%d",
            len(cleared_accounts),
            len(moved_to_review),
            len(requeued),
        )

    def start_workers(self):
        if self._workers:
            return
        self._stop_event.clear()
        worker_count = max(1, self.config.max_accounts)
        for idx in range(worker_count):
            task = asyncio.create_task(
                self._worker_loop(idx + 1), name=f"fulfillment_worker_{idx + 1}"
            )
            self._workers.append(task)
        logger.info("Started %d concurrent fulfillment worker(s)", worker_count)

    async def stop_workers(self):
        self._stop_event.set()
        for task in self._workers:
            task.cancel()
        for task in self._workers:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._workers.clear()

    async def resume_paused_orders(self) -> int:
        """Called when admin resumes queue after fixing balance/sessions."""
        await self.account_manager.set_purchases_paused(False, reason="")
        resumed = 0
        async with self.db.session_factory() as session:
            rows = (
                await session.execute(
                    select(Order)
                    .where(Order.status == "QUEUED_PAUSED")
                    .order_by(Order.created_at.asc())
                )
            ).scalars().all()
            for row in rows:
                row.status = "PENDING"
                session.add(
                    OrderEvent(
                        order_id=row.id,
                        event_type="RESUMED",
                        message="Admin resumed paused fulfillment queue",
                    )
                )
                await self._queue.put(row.id)
                resumed += 1
            await session.commit()
        return resumed

    async def create_order(
        self,
        external_order_id: str,
        idempotency_key: str,
        product_keyword: str,
        requested_value: str,
        is_custom: bool = False,
        pack_label: Optional[str] = None,
        pack_id: Optional[int] = None,
        gaming_uid: Optional[str] = None,
        callback_url: Optional[str] = None,
        source: str = "WEBSITE",
    ) -> tuple[dict, bool]:
        """
        Creates a new persistent order with race-proof idempotency & SSRF callback validation.
        Returns (order_dict, created_new: bool).
        """
        ext_id = external_order_id.strip()
        idem_key = idempotency_key.strip()
        validated_cb = validate_webhook_url(callback_url, self.config.allowed_webhook_hosts)

        async with self.db.session_factory() as session:
            existing = (
                await session.execute(
                    select(Order).where(
                        (Order.idempotency_key == idem_key)
                        | (Order.external_order_id == ext_id)
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return self._serialize_order(existing, include_secrets=False), False

        paused, pause_reason = await self.account_manager.is_purchases_paused()
        if paused:
            raise PermissionError(
                f"Fulfillment is currently paused by safety guard: {pause_reason or 'Admin pause'}"
            )

        pricing = await self.catalog_sync.resolve_order_pricing(
            keyword=product_keyword,
            requested_value=requested_value,
            is_custom=is_custom,
            pack_label=pack_label,
            pack_id=pack_id,
        )

        if pricing["requires_uid"] and not (gaming_uid and gaming_uid.strip()):
            raise ValueError(f"Gaming UID is mandatory for {pricing['product_name']}")

        order_id = f"ORD_{uuid.uuid4().hex[:12].upper()}"

        try:
            async with self.db.session_factory() as session:
                order = Order(
                    id=order_id,
                    external_order_id=ext_id,
                    idempotency_key=idem_key,
                    source=source,
                    product_keyword=pricing["product_keyword"],
                    product_name=pricing["product_name"],
                    pack_label=pricing["pack_label"],
                    requested_value=pricing["target_value"],
                    is_custom=is_custom,
                    gaming_uid=gaming_uid.strip() if gaming_uid else None,
                    status="PENDING",
                    rooter_payable_price=pricing["rooter_payable_price"],
                    margin_percent=pricing["margin_percent"],
                    customer_price=pricing["customer_price"],
                    net_profit=pricing["net_profit"],
                    callback_url=validated_cb,
                )
                session.add(order)
                session.add(
                    OrderEvent(
                        order_id=order_id,
                        event_type="CREATED",
                        message=(
                            f"Order accepted ({source}) | Cost ₹{pricing['rooter_payable_price']:.2f} "
                            f"| Margin {pricing['margin_percent']}% | User ₹{pricing['customer_price']:.2f}"
                        ),
                    )
                )
                await session.commit()
                order_dict = self._serialize_order(order, include_secrets=False)
        except IntegrityError:
            # Concurrent duplicate request raced past initial SELECT -> return existing safely!
            async with self.db.session_factory() as session:
                existing = (
                    await session.execute(
                        select(Order).where(
                            (Order.idempotency_key == idem_key)
                            | (Order.external_order_id == ext_id)
                        )
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    return self._serialize_order(existing, include_secrets=False), False
            raise

        await self._post_or_update_telegram_card(
            order_id=order_id,
            text=self._format_order_card(
                order_dict,
                stage_text="⏳ **Queued — Allocating Rooter Account...**",
            ),
        )

        await self._queue.put(order_id)
        return order_dict, True

    async def _worker_loop(self, worker_num: int):
        while not self._stop_event.is_set():
            try:
                order_id = await self._queue.get()
            except asyncio.CancelledError:
                break

            try:
                await self._process_order(order_id, worker_num)
            except Exception as e:
                logger.exception("Worker #%d unhandled error on %s: %s", worker_num, order_id, e)
            finally:
                self._queue.task_done()

    async def _process_order(self, order_id: str, worker_num: int):
        async with self.db.session_factory() as session:
            order = await session.get(Order, order_id)
            if not order or order.status not in ("PENDING",):
                return
            required_amount = order.rooter_payable_price

        # Allocate one of the 5 Rooter accounts (wait if all eligible accounts are momentarily busy)
        account = None
        for _ in range(90):
            if self._stop_event.is_set():
                return
            acc, alloc_code = await self.account_manager.allocate_account_for_order(
                order_id=order_id,
                required_amount=required_amount,
                alert_callback=self.notifier.send_alert if self.notifier else None,
            )
            if acc is not None:
                account = acc
                break

            if alloc_code == "ALL_ACCOUNTS_BUSY":
                await asyncio.sleep(2.0)
                continue

            async with self.db.session_factory() as session:
                ord_row = await session.get(Order, order_id)
                if ord_row:
                    ord_row.status = "QUEUED_PAUSED"
                    ord_row.error_code = alloc_code
                    ord_row.error_message = "Paused waiting for admin to top up / refresh accounts"
                    session.add(
                        OrderEvent(
                            order_id=order_id,
                            event_type="PAUSED",
                            message=f"Allocation paused: {alloc_code}",
                        )
                    )
                    await session.commit()
                    snap = self._serialize_order(ord_row, include_secrets=False)
            await self._post_or_update_telegram_card(
                order_id=order_id,
                text=self._format_order_card(
                    snap,
                    stage_text="⏸️ **Paused — Waiting for Account Balance / Session (`/resume`)**",
                ),
            )
            return

        if account is None:
            async with self.db.session_factory() as session:
                ord_row = await session.get(Order, order_id)
                if ord_row:
                    ord_row.status = "FAILED"
                    ord_row.error_code = "QUEUE_TIMEOUT"
                    ord_row.error_message = "Timed out waiting for a free Rooter account"
                    ord_row.completed_at = utcnow()
                    session.add(
                        OrderEvent(
                            order_id=order_id,
                            event_type="FAILED",
                            message=ord_row.error_message,
                        )
                    )
                    await session.commit()
                    snap = self._serialize_order(ord_row, include_secrets=False)
            await self._post_or_update_telegram_card(
                order_id=order_id,
                text=self._format_order_card(
                    snap, stage_text="❌ **Failed — Account Queue Timeout**"
                ),
            )
            await self._push_webhook_if_configured(order_id)
            return

        # Mark order PROCESSING before browser checkout starts
        started_mono = time.monotonic()
        async with self.db.session_factory() as session:
            ord_row = await session.get(Order, order_id)
            ord_row.status = "PROCESSING"
            ord_row.account_id = account.id
            ord_row.started_at = utcnow()
            session.add(
                OrderEvent(
                    order_id=order_id,
                    event_type="PROCESSING",
                    message=f"Allocated {account.name} (Worker #{worker_num})",
                )
            )
            await session.commit()
            order_snapshot = self._serialize_order(ord_row, include_secrets=False)

        await self._post_or_update_telegram_card(
            order_id=order_id,
            text=self._format_order_card(
                order_snapshot,
                stage_text=f"⚙️ **Processing on Rooter via Account #{account.id}...**",
            ),
        )

        # Execute decoupled Rooter purchase engine
        product_url = f"{self.config.rooter_base_url}/product/{order_snapshot['product_keyword']}"
        result = await purchase_product(
            product_url=product_url,
            target_value=order_snapshot["requested_value"],
            storage_path=account.session_path,
            status_callback=None,
            confirm_future=None,
            uid_input_callback=None,
            is_custom=order_snapshot["is_custom"],
            selected_label=order_snapshot["pack_label"],
            provided_uid=order_snapshot["gaming_uid"],
            expected_payable_price=order_snapshot["rooter_payable_price"],
            price_tolerance=self.config.price_tolerance_inr,
            dry_run=self.config.dry_run,
            strict_topup_manual_review=self.config.strict_topup_manual_review,
            order_ref=order_id,
        )

        duration = result.get("duration_seconds") or round(time.monotonic() - started_mono, 2)
        outcome_status = result.get("status", "FAILED")
        actual_payable = result.get("payable_price")
        err_code = result.get("error_code")
        mark_unhealthy = (
            "Session expired during checkout" if err_code == "SESSION_EXPIRED" else None
        )
        transient_fail = outcome_status == "FAILED" and err_code in (
            "PAYMENT_FAILED",
            "AUTOMATION_EXCEPTION",
        )

        # Escalate UI drift signals to CatalogSyncService (auto-pauses ONLY the broken product)
        if result.get("ui_drift"):
            await self.catalog_sync.record_ui_drift_signal(
                keyword=order_snapshot["product_keyword"],
                reason=f"{err_code}: {result.get('error', '')}",
                screenshot_path=result.get("screenshot_path"),
            )

        # Release account lock, sync closing wallet balance & apply circuit-breaker if needed
        await self.account_manager.finalize_account_order(
            account_id=account.id,
            order_id=order_id,
            reserved_amount=required_amount,
            actual_spent=actual_payable if outcome_status in ("COMPLETED", "MANUAL_REVIEW") else None,
            outcome=outcome_status,
            mark_unhealthy_reason=mark_unhealthy,
            wallet_after=result.get("wallet_after"),
            transient_failure=transient_fail,
        )

        # Persist final order state with encrypted voucher credentials & exact Decimal profit
        plain_code = result.get("code")
        plain_pin = result.get("pin")
        async with self.db.session_factory() as session:
            ord_row = await session.get(Order, order_id)
            ord_row.status = outcome_status
            ord_row.delivery_type = result.get("delivery_type")
            ord_row.provider_order_id = result.get("provider_order_id")
            ord_row.duration_seconds = duration
            ord_row.screenshot_path = result.get("screenshot_path")
            ord_row.completed_at = utcnow()

            if actual_payable is not None and actual_payable > 0:
                ord_row.rooter_payable_price = round(float(actual_payable), 2)
                ord_row.net_profit = calculate_net_profit(
                    ord_row.customer_price, ord_row.rooter_payable_price
                )

            if outcome_status == "COMPLETED":
                ord_row.encrypted_code = self.cipher.encrypt(plain_code)
                ord_row.encrypted_pin = self.cipher.encrypt(plain_pin)
                ord_row.error_code = None
                ord_row.error_message = None
            else:
                ord_row.error_code = err_code
                ord_row.error_message = result.get("error")

            session.add(
                OrderEvent(
                    order_id=order_id,
                    event_type=outcome_status,
                    message=result.get("error")
                    or f"Completed in {duration}s ({result.get('delivery_type')})",
                )
            )
            await session.commit()
            final_snapshot = self._serialize_order(ord_row, include_secrets=False)

        if outcome_status == "MANUAL_REVIEW":
            await _send_notifier_alert(
                self.notifier,
                f"⚠️ **MANUAL REVIEW REQUIRED:** Order `{final_snapshot['external_order_id']}` "
                f"({final_snapshot['product_name']}). Rooter ID: `{final_snapshot.get('provider_order_id') or 'N/A'}`. "
                "Verify screenshot on Admin Panel — do NOT auto-refund or auto-retry!",
                alert_type="MANUAL_REVIEW",
                severity="WARNING",
                title=f"Manual Review: {final_snapshot['external_order_id']}",
                order_id=order_id,
                product_keyword=final_snapshot["product_keyword"],
                screenshot_path=final_snapshot.get("screenshot_path"),
            )

        # Push HMAC-signed webhook with exponential backoff retries if callback_url provided
        exchange_delivery_label = "📦 Ready for Exchange Pickup"
        if outcome_status == "COMPLETED" and final_snapshot.get("callback_url"):
            pushed = await self._push_webhook_if_configured(order_id)
            if pushed:
                self._exchange_received_orders.add(order_id)
                exchange_delivery_label = "✅ Received by Exchange (Webhook Confirmed)"
            else:
                exchange_delivery_label = "⚠️ Webhook Pending — Ready via API Poll"
        elif outcome_status in ("FAILED", "MANUAL_REVIEW") and final_snapshot.get("callback_url"):
            await self._push_webhook_if_configured(order_id)

        # Update Telegram Order Card in-place (graceful no-op in headless Website-only mode)
        if outcome_status == "COMPLETED":
            updated_text = self._format_completed_card(
                final_snapshot,
                code=plain_code,
                pin=plain_pin,
                exchange_delivery_label=exchange_delivery_label,
            )
            await self._post_or_update_telegram_card(order_id=order_id, text=updated_text)
        elif outcome_status == "MANUAL_REVIEW":
            updated_text = self._format_order_card(
                final_snapshot,
                stage_text=(
                    f"⚠️ **MANUAL REVIEW REQUIRED** ({duration:.1f}s)\n"
                    f"• **Reason:** {final_snapshot.get('error_message')}\n"
                    f"• **Rooter Order ID:** `{final_snapshot.get('provider_order_id') or 'N/A'}`\n"
                    "• Auto-retry disabled for safety. Verify on Rooter & resolve via Admin Panel."
                ),
            )
            await self._post_or_update_telegram_card(
                order_id=order_id,
                text=updated_text,
                followup_photo=final_snapshot.get("screenshot_path"),
            )
        else:
            updated_text = self._format_order_card(
                final_snapshot,
                stage_text=(
                    f"❌ **Order Failed** ({duration:.1f}s)\n"
                    f"• **Code:** `{final_snapshot.get('error_code') or 'FAILED'}`\n"
                    f"• **Reason:** {final_snapshot.get('error_message') or 'Unknown error'}\n"
                    "• Exchange can trigger instant auto-refund."
                ),
            )
            await self._post_or_update_telegram_card(
                order_id=order_id,
                text=updated_text,
                followup_photo=final_snapshot.get("screenshot_path"),
            )

    async def _push_webhook_if_configured(self, order_id: str) -> bool:
        """Delivers HMAC-SHA256 signed webhook with exponential backoff retries (0s, 1s, 3s, 8s)."""
        data = await self.get_order(order_id, include_secrets=True, mark_exchange_received=False)
        if not data or not data.get("callback_url"):
            return False

        raw_body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.config.website_api_secret:
            headers["X-Api-Secret"] = self.config.website_api_secret
        if self.config.effective_webhook_secret:
            ts, sig = sign_webhook_payload(raw_body, self.config.effective_webhook_secret)
            headers["X-Webhook-Timestamp"] = ts
            headers["X-Webhook-Signature"] = sig

        for delay in (0.0, 1.0, 3.0, 8.0):
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.post(
                        data["callback_url"], content=raw_body, headers=headers
                    )
                    if 200 <= resp.status_code < 300:
                        async with self.db.session_factory() as session:
                            ord_row = await session.get(Order, order_id)
                            if ord_row:
                                ord_row.webhook_delivered = True
                                session.add(
                                    OrderEvent(
                                        order_id=order_id,
                                        event_type="WEBHOOK_DELIVERED",
                                        message=f"Signed webhook delivered (HTTP {resp.status_code})",
                                    )
                                )
                                await session.commit()
                        return True
                    logger.warning(
                        "Webhook callback failed for %s: HTTP %d", order_id, resp.status_code
                    )
            except Exception as e:
                logger.warning("Webhook callback retry error for %s: %s", order_id, e)
        return False

    async def retry_webhook(self, order_ref: str) -> dict:
        """Admin-triggered manual webhook re-dispatch for orders whose callback failed during NestJS downtime."""
        data = await self.get_order(order_ref, include_secrets=False, mark_exchange_received=False)
        if not data:
            return {"ok": False, "error": "Order not found"}
        if not data.get("callback_url"):
            return {"ok": False, "error": "Order has no callback_url configured"}
        delivered = await self._push_webhook_if_configured(data["order_id"])
        return {
            "ok": delivered,
            "order_id": data["order_id"],
            "external_order_id": data["external_order_id"],
            "webhook_delivered": delivered,
        }

    async def get_order(
        self,
        order_ref: str,
        include_secrets: bool = False,
        mark_exchange_received: bool = False,
    ) -> Optional[dict]:
        """Fetches order by internal ID or external_order_id."""
        ref = order_ref.strip()
        async with self.db.session_factory() as session:
            order = await session.get(Order, ref)
            if order is None:
                order = (
                    await session.execute(
                        select(Order).where(Order.external_order_id == ref)
                    )
                ).scalar_one_or_none()
            if order is None:
                return None

            data = self._serialize_order(order, include_secrets=include_secrets)

        if (
            mark_exchange_received
            and data["status"] == "COMPLETED"
            and data["order_id"] not in self._exchange_received_orders
        ):
            self._exchange_received_orders.add(data["order_id"])
            updated_text = self._format_completed_card(
                data,
                code=data.get("code"),
                pin=data.get("pin"),
                exchange_delivery_label="✅ Received by Exchange",
            )
            asyncio.create_task(
                self._post_or_update_telegram_card(order_id=data["order_id"], text=updated_text)
            )

        return data

    async def list_recent_orders(
        self,
        limit: int = 25,
        status: Optional[str] = None,
        offset: int = 0,
    ) -> list[dict]:
        async with self.db.session_factory() as session:
            stmt = (
                select(Order)
                .order_by(desc(Order.created_at))
                .offset(max(0, offset))
                .limit(min(200, max(1, limit)))
            )
            if status:
                stmt = stmt.where(Order.status == status.upper())
            rows = (await session.execute(stmt)).scalars().all()
            return [self._serialize_order(r, include_secrets=False) for r in rows]

    async def get_analytics_stats(self, days: int = 14) -> dict:
        """Returns summary metrics + daily time-series formatted for React Recharts Admin Dashboard."""
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        since = today_start - timedelta(days=max(1, min(90, days)))
        async with self.db.session_factory() as session:
            total = (await session.execute(select(func.count(Order.id)))).scalar() or 0
            completed = (
                await session.execute(select(func.count(Order.id)).where(Order.status == "COMPLETED"))
            ).scalar() or 0
            failed = (
                await session.execute(select(func.count(Order.id)).where(Order.status == "FAILED"))
            ).scalar() or 0
            review = (
                await session.execute(select(func.count(Order.id)).where(Order.status == "MANUAL_REVIEW"))
            ).scalar() or 0

            rev, cost, profit, avg_t = (
                await session.execute(
                    select(
                        func.coalesce(func.sum(Order.customer_price), 0.0),
                        func.coalesce(func.sum(Order.rooter_payable_price), 0.0),
                        func.coalesce(func.sum(Order.net_profit), 0.0),
                        func.coalesce(func.avg(Order.duration_seconds), 0.0),
                    ).where(Order.status == "COMPLETED")
                )
            ).one()

            recent_completed = (
                await session.execute(
                    select(
                        Order.created_at,
                        Order.customer_price,
                        Order.rooter_payable_price,
                        Order.net_profit,
                    )
                    .where(Order.status == "COMPLETED", Order.created_at >= since)
                    .order_by(Order.created_at.asc())
                )
            ).all()

        daily_map: dict[str, dict] = {}
        for dt, c_price, r_cost, n_prof in recent_completed:
            day_key = dt.strftime("%Y-%m-%d")
            bucket = daily_map.setdefault(
                day_key,
                {"date": day_key, "orders": 0, "revenue": 0.0, "cost": 0.0, "profit": 0.0},
            )
            bucket["orders"] += 1
            bucket["revenue"] = round(bucket["revenue"] + float(c_price), 2)
            bucket["cost"] = round(bucket["cost"] + float(r_cost), 2)
            bucket["profit"] = round(bucket["profit"] + float(n_prof), 2)

        return {
            "summary": {
                "total_orders": total,
                "completed_orders": completed,
                "failed_orders": failed,
                "manual_review_orders": review,
                "total_revenue": round(float(rev), 2),
                "total_cost": round(float(cost), 2),
                "total_profit": round(float(profit), 2),
                "avg_delivery_seconds": round(float(avg_t), 2),
            },
            "daily_series": list(daily_map.values()),
        }

    async def resolve_manual_review(
        self,
        order_ref: str,
        new_status: str,
        code: Optional[str] = None,
        pin: Optional[str] = None,
        note: str = "Resolved by admin",
        refund_account_balance: bool = True,
    ) -> Optional[dict]:
        target_status = new_status.upper().strip()
        if target_status not in ("COMPLETED", "FAILED"):
            raise ValueError("new_status must be COMPLETED or FAILED")

        prev_status = None
        acc_id = None
        held_cost = 0.0

        async with self.db.session_factory() as session:
            order = await session.get(Order, order_ref)
            if order is None:
                order = (
                    await session.execute(
                        select(Order).where(Order.external_order_id == order_ref)
                    )
                ).scalar_one_or_none()
            if order is None:
                return None

            prev_status = order.status
            acc_id = order.account_id
            held_cost = order.rooter_payable_price or 0.0

            order.status = target_status
            order.completed_at = utcnow()
            if target_status == "COMPLETED":
                if code:
                    order.encrypted_code = self.cipher.encrypt(code.strip())
                if pin:
                    order.encrypted_pin = self.cipher.encrypt(pin.strip())
                order.error_code = None
                order.error_message = None
            else:
                order.error_code = "ADMIN_MARKED_FAILED"
                order.error_message = note

            session.add(
                OrderEvent(
                    order_id=order.id,
                    event_type=f"ADMIN_RESOLVE_{target_status}",
                    message=note,
                )
            )
            await session.commit()
            data = self._serialize_order(order, include_secrets=True)

        # Ledger reconciliation: if MANUAL_REVIEW -> FAILED, restore held balance back to Rooter account!
        if (
            prev_status == "MANUAL_REVIEW"
            and target_status == "FAILED"
            and refund_account_balance
            and acc_id
            and held_cost > 0
        ):
            await self.account_manager.refund_manual_review_hold(
                account_id=acc_id,
                order_id=data["order_id"],
                refund_amount=held_cost,
                note=f"Refunded hold on {data['external_order_id']}: {note}",
            )

        if target_status == "COMPLETED":
            await self._post_or_update_telegram_card(
                order_id=data["order_id"],
                text=self._format_completed_card(
                    data,
                    code=data.get("code"),
                    pin=data.get("pin"),
                    exchange_delivery_label="✅ Manually Verified & Ready",
                ),
            )
        else:
            await self._post_or_update_telegram_card(
                order_id=data["order_id"],
                text=self._format_order_card(
                    data,
                    stage_text=f"❌ **Admin Resolved as FAILED**\n• **Note:** {note}",
                ),
            )

        if data.get("callback_url"):
            await self._push_webhook_if_configured(data["order_id"])

        return data

    def _serialize_order(self, order: Order, include_secrets: bool = False) -> dict:
        payload = {
            "order_id": order.id,
            "external_order_id": order.external_order_id,
            "source": order.source,
            "status": order.status,
            "delivery_type": order.delivery_type,
            "product_keyword": order.product_keyword,
            "product_name": order.product_name,
            "pack_label": order.pack_label,
            "requested_value": order.requested_value,
            "is_custom": order.is_custom,
            "gaming_uid": order.gaming_uid,
            "account_id": order.account_id,
            "rooter_payable_price": order.rooter_payable_price,
            "margin_percent": order.margin_percent,
            "customer_price": order.customer_price,
            "net_profit": order.net_profit,
            "provider_order_id": order.provider_order_id,
            "duration_seconds": order.duration_seconds,
            "error_code": order.error_code,
            "error_message": order.error_message,
            "has_screenshot": bool(order.screenshot_path and os.path.exists(order.screenshot_path)),
            "screenshot_path": order.screenshot_path,
            "callback_url": order.callback_url,
            "webhook_delivered": order.webhook_delivered,
            "created_at": order.created_at.isoformat() if order.created_at else None,
            "started_at": order.started_at.isoformat() if order.started_at else None,
            "completed_at": order.completed_at.isoformat() if order.completed_at else None,
        }
        if include_secrets and order.status == "COMPLETED":
            payload["code"] = self.cipher.decrypt(order.encrypted_code)
            payload["pin"] = self.cipher.decrypt(order.encrypted_pin)
        return payload

    def _format_order_card(self, order: dict, stage_text: str) -> str:
        uid_line = f"\n🎮 **UID:** `{order['gaming_uid']}`" if order.get("gaming_uid") else ""
        acc_line = f" | 🏦 **Acc:** `#{order['account_id']}`" if order.get("account_id") else ""
        return (
            f"🛒 **Exchange Order `{order['external_order_id']}`**\n"
            f"🆔 `{order['order_id']}`{acc_line}\n"
            f"📦 **Product:** {order['product_name']} (`{order['pack_label'] or order['requested_value']}`){uid_line}\n"
            f"💵 **Cost:** ₹{order['rooter_payable_price']:.2f} | "
            f"**Paid:** ₹{order['customer_price']:.2f} (+{order['margin_percent']}%)\n\n"
            f"{stage_text}"
        )

    def _format_completed_card(
        self,
        order: dict,
        code: Optional[str],
        pin: Optional[str],
        exchange_delivery_label: str,
    ) -> str:
        uid_line = f"\n🎮 **UID:** `{order['gaming_uid']}`" if order.get("gaming_uid") else ""
        code_line = f"\n🎟️ **Code:** `{code}`" if code else ""
        pin_line = f"\n🔒 **PIN:** `{pin}`" if pin else ""
        ref_line = (
            f"\n🧾 **Rooter ID:** `{order['provider_order_id']}`"
            if order.get("provider_order_id")
            else ""
        )
        duration = order.get("duration_seconds")
        time_str = f"{duration:.1f}s" if duration is not None else "N/A"
        return (
            f"✅ **ORDER DELIVERED!**\n"
            f"🛒 **Exchange Order:** `{order['external_order_id']}`\n"
            f"🆔 **Internal:** `{order['order_id']}` | 🏦 **Account:** `#{order.get('account_id')}`\n"
            f"📦 **Product:** {order['product_name']} (`{order['pack_label'] or order['requested_value']}`){uid_line}"
            f"{code_line}{pin_line}{ref_line}\n\n"
            f"💰 **Cost:** ₹{order['rooter_payable_price']:.2f} | "
            f"**User Paid:** ₹{order['customer_price']:.2f} | "
            f"**Profit:** ₹{order['net_profit']:.2f}\n"
            f"⏱️ **Delivery Time:** `{time_str}`\n"
            f"📡 **Status:** {exchange_delivery_label}"
        )

    async def _post_or_update_telegram_card(
        self,
        order_id: str,
        text: str,
        followup_photo: Optional[str] = None,
    ):
        if not self.notifier:
            return
        existing = self._order_tg_messages.get(order_id)
        if not existing:
            sent = await self.notifier.send_order_card(text)
            if sent:
                self._order_tg_messages[order_id] = sent
                primary_chat, primary_msg = sent[0]
                try:
                    async with self.db.session_factory() as session:
                        ord_row = await session.get(Order, order_id)
                        if ord_row:
                            ord_row.telegram_chat_id = primary_chat
                            ord_row.telegram_message_id = primary_msg
                            await session.commit()
                except Exception:
                    pass
        else:
            await self.notifier.edit_order_card(existing, text)

        if followup_photo and os.path.exists(followup_photo):
            await self.notifier.send_photo_to_admins(
                followup_photo,
                caption=f"📸 Receipt / Debug Screenshot for `{order_id}`",
            )
