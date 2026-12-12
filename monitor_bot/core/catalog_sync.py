import asyncio
import inspect
import json
import logging
from datetime import timedelta, timezone
from pathlib import Path
from typing import Optional, Callable, Awaitable, Any

from sqlalchemy import delete, desc, select

from monitor_bot.config import Config
from monitor_bot.core.account_manager import AccountManager
from monitor_bot.core.database import (
    CatalogPack,
    CatalogProduct,
    Database,
    SyncRun,
    utcnow,
)
from monitor_bot.core.pricing import (
    calculate_customer_price,
    get_global_margin,
    resolve_effective_margin,
)
from monitor_bot.rooter_client import fetch_live_denominations

logger = logging.getLogger(__name__)

CATALOG_JSON_PATH = Path(__file__).resolve().parent.parent.parent / "catalog" / "giftcards.json"
DEFAULT_UID_KEYWORDS = ("bgmi", "free-fire", "pubg", "valorant", "cod", "mobile-legends")


async def _dispatch_alert(
    alert_callback: Optional[Callable[..., Awaitable[Any]]],
    text: str,
    **meta: Any,
):
    """Calls V3 structured notifier with metadata, falling back cleanly to 1-arg V2/test notifiers."""
    if not alert_callback:
        return
    try:
        sig = inspect.signature(alert_callback)
        accepts_kwargs = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if accepts_kwargs:
            await alert_callback(text, **meta)
            return
        supported = {k: v for k, v in meta.items() if k in sig.parameters}
        if supported:
            await alert_callback(text, **supported)
            return
    except (TypeError, ValueError):
        pass
    await alert_callback(text)


def compute_product_stock_status(
    in_stock_count: int,
    oos_count: int,
    allow_custom: bool = False,
) -> str:
    if in_stock_count > 0 and oos_count > 0:
        return "PARTIAL"
    if in_stock_count > 0:
        return "IN_STOCK"
    if oos_count == 0 and allow_custom:
        return "IN_STOCK"
    return "OUT_OF_STOCK"


class CatalogSyncService:
    """
    Seeds catalog from giftcards.json without overwriting custom margins,
    syncs live Rooter prices/stock periodically, resolves exact pack_id pricing,
    and auto-detects + auto-pauses single products experiencing Rooter UI Drift.
    """

    def __init__(
        self,
        db: Database,
        account_manager: AccountManager,
        config: Config,
        alert_callback: Optional[Callable[..., Awaitable[Any]]] = None,
    ):
        self.db = db
        self.account_manager = account_manager
        self.config = config
        self.alert_callback = alert_callback
        self._sync_lock = asyncio.Lock()
        self._bg_task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()

    async def seed_from_json(self):
        """Loads giftcards.json into DB without wiping existing margins or synced prices."""
        if not CATALOG_JSON_PATH.is_file():
            logger.warning("Catalog file not found at %s", CATALOG_JSON_PATH)
            return

        with CATALOG_JSON_PATH.open("r", encoding="utf-8") as f:
            raw_catalog = json.load(f)

        async with self.db.session_factory() as session:
            for category, apps in raw_catalog.items():
                if not isinstance(apps, dict):
                    continue
                for app_name, app_info in apps.items():
                    if isinstance(app_info, dict):
                        keyword = str(
                            app_info.get("keyword") or app_name.lower().replace(" ", "-")
                        ).strip().lower()
                        fallback_values = app_info.get("values", [])
                        allow_custom = bool(app_info.get("allow_custom", False))
                        min_custom = app_info.get("min_custom")
                        max_custom = app_info.get("max_custom")
                        requires_uid = bool(
                            app_info.get(
                                "requires_uid",
                                any(k in keyword for k in DEFAULT_UID_KEYWORDS),
                            )
                        )
                        uid_label = app_info.get("uid_label") or (
                            "Player UID / Character ID" if requires_uid else None
                        )
                    else:
                        keyword = app_name.lower().replace(" ", "-")
                        fallback_values = app_info if isinstance(app_info, list) else []
                        allow_custom = False
                        min_custom = None
                        max_custom = None
                        requires_uid = any(k in keyword for k in DEFAULT_UID_KEYWORDS)
                        uid_label = "Player UID / Character ID" if requires_uid else None

                    result = await session.execute(
                        select(CatalogProduct).where(CatalogProduct.keyword == keyword)
                    )
                    product = result.scalar_one_or_none()

                    if product is None:
                        product = CatalogProduct(
                            keyword=keyword,
                            name=app_name,
                            category=category,
                            allow_custom=allow_custom,
                            min_custom=float(min_custom) if min_custom is not None else None,
                            max_custom=float(max_custom) if max_custom is not None else None,
                            requires_uid=requires_uid,
                            uid_label=uid_label,
                            is_topup_mode=requires_uid,
                            is_active=True,
                        )
                        session.add(product)
                        await session.flush()

                        for val in fallback_values:
                            try:
                                num = round(float(val), 2)
                            except (TypeError, ValueError):
                                continue
                            session.add(
                                CatalogPack(
                                    product_id=product.id,
                                    label=f"₹{val}",
                                    denomination=f"₹{val}",
                                    face_value=num,
                                    rooter_payable_price=num,
                                    discount_percent=0.0,
                                    in_stock=True,
                                )
                            )
                    else:
                        product.name = app_name
                        product.category = category
                        if min_custom is not None:
                            product.min_custom = float(min_custom)
                        if max_custom is not None:
                            product.max_custom = float(max_custom)
                        if uid_label and not product.uid_label:
                            product.uid_label = uid_label

            await session.commit()
        logger.info("Catalog seeded/verified from %s", CATALOG_JSON_PATH.name)

    async def record_ui_drift_signal(
        self,
        keyword: str,
        reason: str,
        screenshot_path: Optional[str] = None,
    ):
        """
        Tracks consecutive UI/selector anomalies per product.
        Once ui_drift_alert_threshold is hit, auto-pauses ONLY that product
        and fires a CRITICAL UI_DRIFT alert so the remaining catalog keeps selling.
        """
        should_alert = False
        prod_name = keyword
        drift_count = 0

        async with self.db.session_factory() as session:
            prod = (
                await session.execute(
                    select(CatalogProduct).where(CatalogProduct.keyword == keyword.strip().lower())
                )
            ).scalar_one_or_none()
            if not prod:
                return
            prod_name = prod.name
            prod.ui_drift_count = (prod.ui_drift_count or 0) + 1
            drift_count = prod.ui_drift_count
            if drift_count >= self.config.ui_drift_alert_threshold:
                prod.is_active = False
                prod.auto_paused_reason = f"UI Drift detected ({drift_count}x): {reason[:180]}"
                should_alert = True
            await session.commit()

        if should_alert and self.alert_callback:
            await _dispatch_alert(
                self.alert_callback,
                f"🚨 **UI DRIFT ALERT:** Product `{prod_name}` (`{keyword}`) hit {drift_count} consecutive "
                f"UI/selector anomalies ({reason}). Auto-paused ONLY this product so all other products keep running.",
                alert_type="UI_DRIFT",
                severity="CRITICAL",
                title=f"UI Drift Auto-Paused: {prod_name}",
                product_keyword=keyword,
                screenshot_path=screenshot_path,
            )

    async def set_product_active(self, keyword: str, is_active: bool) -> Optional[dict]:
        """Admin toggle to enable/disable a product and clear any UI-drift auto-pause state."""
        async with self.db.session_factory() as session:
            prod = (
                await session.execute(
                    select(CatalogProduct).where(CatalogProduct.keyword == keyword.strip().lower())
                )
            ).scalar_one_or_none()
            if not prod:
                return None
            prod.is_active = is_active
            if is_active:
                prod.ui_drift_count = 0
                prod.auto_paused_reason = None
            await session.commit()
            return {
                "keyword": prod.keyword,
                "name": prod.name,
                "is_active": prod.is_active,
                "ui_drift_count": prod.ui_drift_count,
                "auto_paused_reason": prod.auto_paused_reason,
            }

    async def _pick_sync_storage_path(self) -> Optional[str]:
        accounts = await self.account_manager.list_accounts_summary()
        for acc in accounts:
            if acc["is_healthy"] and acc["has_session_file"]:
                return await self.account_manager.get_session_path(acc["id"])
        for acc in accounts:
            if acc["has_session_file"]:
                return await self.account_manager.get_session_path(acc["id"])
        return None

    async def sync_single_product(
        self,
        keyword: str,
        storage_path: Optional[str] = None,
    ) -> dict:
        async with self.db.session_factory() as session:
            result = await session.execute(
                select(CatalogProduct).where(CatalogProduct.keyword == keyword.strip().lower())
            )
            product = result.scalar_one_or_none()
            if product is None:
                return {"ok": False, "keyword": keyword, "error": "Product not found"}
            product_id = product.id
            product_name = product.name
            prev_packs = (
                await session.execute(
                    select(CatalogPack).where(CatalogPack.product_id == product_id)
                )
            ).scalars().all()
            was_synced_before = product.last_synced_at is not None
            prev_in_stock = sum(1 for p in prev_packs if p.in_stock)
            prev_oos = sum(1 for p in prev_packs if not p.in_stock)
            prev_status = (
                compute_product_stock_status(prev_in_stock, prev_oos, product.allow_custom)
                if was_synced_before
                else None
            )

        product_url = f"{self.config.rooter_base_url}/product/{keyword}"
        effective_storage = storage_path or await self._pick_sync_storage_path()

        try:
            live_data = await fetch_live_denominations(product_url, storage_path=effective_storage)

            if live_data.get("ui_drift_suspected"):
                await self.record_ui_drift_signal(
                    keyword=keyword,
                    reason="HTTP 200 but 0 packs and no custom input detected on Rooter page",
                    screenshot_path=live_data.get("drift_screenshot_path"),
                )

            all_options = live_data.get("all_options", [])
            in_stock_options = live_data.get("options", [])
            oos_count = int(live_data.get("out_of_stock_count", 0))

            async with self.db.session_factory() as session:
                prod = await session.get(CatalogProduct, product_id)
                if prod is None:
                    return {"ok": False, "keyword": keyword, "error": "Product disappeared"}

                prod.allow_custom = bool(live_data.get("allow_custom", prod.allow_custom))
                if prod.allow_custom:
                    if prod.min_custom is None:
                        prod.min_custom = 10.0
                    if prod.max_custom is None:
                        prod.max_custom = 10000.0

                is_topup = bool(live_data.get("is_topup_mode", False))
                prod.is_topup_mode = is_topup
                if is_topup:
                    prod.requires_uid = True
                    if not prod.uid_label:
                        prod.uid_label = f"{product_name} UID / Game ID"

                new_in_stock = 0
                new_oos = 0
                if all_options or in_stock_options:
                    prod.ui_drift_count = 0
                    await session.execute(
                        delete(CatalogPack).where(CatalogPack.product_id == prod.id)
                    )
                    source_items = all_options if all_options else in_stock_options
                    for item in source_items:
                        payable_raw = item.get("payable_price") or item.get("payable_price_candidate")
                        face_raw = item.get("face_value") or item.get("original_price_candidate") or payable_raw
                        try:
                            payable = round(float(payable_raw), 2) if payable_raw is not None else None
                            face = round(float(face_raw), 2) if face_raw is not None else payable
                        except (TypeError, ValueError):
                            payable = None
                            face = None

                        if payable is None or payable <= 0:
                            continue

                        in_stock = (
                            bool(item.get("in_stock"))
                            if "in_stock" in item
                            else item.get("stock_status") == "IN STOCK"
                        )
                        if in_stock:
                            new_in_stock += 1
                        else:
                            new_oos += 1

                        session.add(
                            CatalogPack(
                                product_id=prod.id,
                                label=str(item.get("label", f"₹{payable}"))[:180],
                                denomination=str(item.get("denomination", f"₹{face}"))[:120],
                                face_value=face or payable,
                                rooter_payable_price=payable,
                                discount_percent=float(item.get("discount_percent", 0.0) or 0.0),
                                in_stock=in_stock,
                            )
                        )

                prod.last_synced_at = utcnow()
                prod.last_sync_error = None
                await session.commit()

            new_status = compute_product_stock_status(new_in_stock, new_oos, prod.allow_custom)
            transition = None
            if prev_status and prev_status != "OUT_OF_STOCK" and new_status == "OUT_OF_STOCK":
                transition = "WENT_OOS"
            elif prev_status == "OUT_OF_STOCK" and new_status != "OUT_OF_STOCK":
                transition = "BACK_IN_STOCK"

            return {
                "ok": True,
                "keyword": keyword,
                "product_name": product_name,
                "in_stock_count": new_in_stock,
                "oos_count": new_oos or oos_count,
                "total_packs": new_in_stock + new_oos,
                "stock_status": new_status,
                "transition": transition,
            }

        except Exception as e:
            err_text = str(e)[:240]
            async with self.db.session_factory() as session:
                prod = await session.get(CatalogProduct, product_id)
                if prod:
                    prod.last_sync_error = err_text
                    await session.commit()
            logger.warning("Catalog sync failed for %s: %s", keyword, err_text)
            return {"ok": False, "keyword": keyword, "error": err_text}

    async def sync_all_products(self, trigger: str = "scheduled") -> dict:
        if self._sync_lock.locked():
            return {"ok": False, "status": "ALREADY_RUNNING", "message": "Sync already in progress"}

        async with self._sync_lock:
            async with self.db.session_factory() as session:
                products = (
                    await session.execute(
                        select(CatalogProduct)
                        .where(CatalogProduct.is_active == True)  # noqa: E712
                        .order_by(CatalogProduct.id.asc())
                    )
                ).scalars().all()
                keywords = [p.keyword for p in products]

                run = SyncRun(
                    status="RUNNING",
                    products_total=len(keywords),
                    products_synced=0,
                    products_failed=0,
                )
                session.add(run)
                await session.commit()
                run_id = run.id

            storage_path = await self._pick_sync_storage_path()
            synced = 0
            failed = 0
            errors: list[str] = []
            went_oos: list[str] = []
            back_in_stock: list[str] = []
            all_oos_products: list[str] = []

            for kw in keywords:
                if self._stop_event.is_set():
                    break
                res = await self.sync_single_product(kw, storage_path=storage_path)
                if res.get("ok"):
                    synced += 1
                    if res.get("stock_status") == "OUT_OF_STOCK":
                        all_oos_products.append(res.get("product_name", kw))
                    if res.get("transition") == "WENT_OOS":
                        went_oos.append(res.get("product_name", kw))
                    elif res.get("transition") == "BACK_IN_STOCK":
                        back_in_stock.append(res.get("product_name", kw))
                else:
                    failed += 1
                    errors.append(f"{kw}: {res.get('error', 'unknown')}")
                await asyncio.sleep(1.0)

            final_status = "SUCCESS" if failed == 0 else ("PARTIAL" if synced > 0 else "FAILED")
            error_summary = "; ".join(errors[:6]) if errors else None

            async with self.db.session_factory() as session:
                run_row = await session.get(SyncRun, run_id)
                if run_row:
                    run_row.finished_at = utcnow()
                    run_row.status = final_status
                    run_row.products_synced = synced
                    run_row.products_failed = failed
                    run_row.error_summary = error_summary
                    await session.commit()

            logger.info(
                "Catalog sync (%s) finished: %s (%d/%d ok, %d failed, %d OOS)",
                trigger,
                final_status,
                synced,
                len(keywords),
                failed,
                len(all_oos_products),
            )

            if self.alert_callback:
                if final_status == "FAILED":
                    await _dispatch_alert(
                        self.alert_callback,
                        f"⚠️ **Catalog Sync Failed ({trigger})**\n"
                        f"Synced: {synced}/{len(keywords)} | Failed: {failed}\n"
                        f"Reason: `{error_summary or 'Unknown'}`",
                        alert_type="SYNC_FAILED",
                        severity="CRITICAL",
                        title="Catalog Sync Failed",
                    )
                elif went_oos or back_in_stock:
                    alert_lines = ["📢 *Rooter Stock Change Alert*"]
                    if went_oos:
                        alert_lines.append("\n🔴 *Went OUT OF STOCK:*")
                        alert_lines.extend(f"• {name}" for name in went_oos)
                    if back_in_stock:
                        alert_lines.append("\n🟢 *Back IN STOCK:*")
                        alert_lines.extend(f"• {name}" for name in back_in_stock)
                    await _dispatch_alert(
                        self.alert_callback,
                        "\n".join(alert_lines),
                        alert_type="STOCK_CHANGE",
                        severity="INFO",
                        title="Rooter Stock Change",
                    )

            return {
                "ok": final_status in ("SUCCESS", "PARTIAL"),
                "status": final_status,
                "products_total": len(keywords),
                "products_synced": synced,
                "products_failed": failed,
                "oos_products": all_oos_products,
                "error_summary": error_summary,
            }

    def start_background_loop(self):
        if self._bg_task and not self._bg_task.done():
            return
        self._stop_event.clear()
        self._bg_task = asyncio.create_task(self._periodic_loop(), name="catalog_sync_loop")

    async def stop_background_loop(self):
        self._stop_event.set()
        if self._bg_task and not self._bg_task.done():
            self._bg_task.cancel()
            try:
                await self._bg_task
            except asyncio.CancelledError:
                pass

    async def _periodic_loop(self):
        interval_sec = max(300, self.config.catalog_sync_interval_minutes * 60)
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=20.0)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            try:
                status = await self.get_sync_status()
                if status["is_stale"] or status["last_successful_sync_at"] is None:
                    await self.sync_all_products(trigger="scheduled")
            except Exception as e:
                logger.exception("Periodic catalog sync loop error: %s", e)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval_sec)
            except asyncio.TimeoutError:
                continue

    async def get_sync_status(self) -> dict:
        async with self.db.session_factory() as session:
            last_run = (
                await session.execute(select(SyncRun).order_by(desc(SyncRun.id)).limit(1))
            ).scalar_one_or_none()

            last_ok = (
                await session.execute(
                    select(SyncRun)
                    .where(SyncRun.status.in_(["SUCCESS", "PARTIAL"]))
                    .order_by(desc(SyncRun.id))
                    .limit(1)
                )
            ).scalar_one_or_none()

            stale_threshold = utcnow() - timedelta(
                minutes=self.config.catalog_sync_interval_minutes * 2
            )
            last_ok_time = last_ok.finished_at if last_ok else None
            if last_ok_time and last_ok_time.tzinfo is None:
                last_ok_time = last_ok_time.replace(tzinfo=timezone.utc)

            is_stale = last_ok_time is None or last_ok_time < stale_threshold

            return {
                "is_running": self._sync_lock.locked(),
                "interval_minutes": self.config.catalog_sync_interval_minutes,
                "is_stale": is_stale,
                "last_successful_sync_at": last_ok_time.isoformat() if last_ok_time else None,
                "last_run": (
                    {
                        "id": last_run.id,
                        "status": last_run.status,
                        "started_at": last_run.started_at.isoformat() if last_run.started_at else None,
                        "finished_at": last_run.finished_at.isoformat() if last_run.finished_at else None,
                        "products_total": last_run.products_total,
                        "products_synced": last_run.products_synced,
                        "products_failed": last_run.products_failed,
                        "error_summary": last_run.error_summary,
                    }
                    if last_run
                    else None
                ),
            }

    async def get_stock_report(self) -> dict:
        """Returns grouped stock status (in_stock, partial, out_of_stock, paused_products)."""
        catalog = await self.get_catalog_for_api(include_inactive=True)
        in_stock = []
        partial = []
        out_of_stock = []
        paused_products = []
        status_by_keyword: dict[str, str] = {}

        for p in catalog["products"]:
            st = p["stock_status"]
            status_by_keyword[p["keyword"]] = st
            oos_packs = [pk["denomination"] for pk in p["packs"] if not pk["in_stock"]]
            entry = {
                "name": p["name"],
                "keyword": p["keyword"],
                "category": p["category"],
                "is_active": p["is_active"],
                "ui_drift_count": p["ui_drift_count"],
                "auto_paused_reason": p["auto_paused_reason"],
                "in_stock_count": p["in_stock_pack_count"],
                "oos_count": p["out_of_stock_pack_count"],
                "oos_packs": oos_packs,
                "allow_custom": p["allow_custom"],
                "stock_status": st,
            }
            if not p["is_active"]:
                paused_products.append(entry)
            if st == "OUT_OF_STOCK":
                out_of_stock.append(entry)
            elif st == "PARTIAL":
                partial.append(entry)
            else:
                in_stock.append(entry)

        return {
            "in_stock": in_stock,
            "partial": partial,
            "out_of_stock": out_of_stock,
            "paused_products": paused_products,
            "status_by_keyword": status_by_keyword,
            "sync_status": catalog["sync_status"],
        }

    async def _serialize_product(
        self,
        session,
        prod: CatalogProduct,
        global_margin: float,
    ) -> dict:
        packs = (
            await session.execute(
                select(CatalogPack)
                .where(CatalogPack.product_id == prod.id)
                .order_by(CatalogPack.rooter_payable_price.asc(), CatalogPack.id.asc())
            )
        ).scalars().all()

        effective_margin = (
            round(float(prod.margin_percent_override), 2)
            if prod.margin_percent_override is not None
            else global_margin
        )

        pack_list = []
        in_stock_cnt = 0
        oos_cnt = 0
        for pk in packs:
            if pk.in_stock:
                in_stock_cnt += 1
            else:
                oos_cnt += 1
            customer_price, _net_profit = calculate_customer_price(
                pk.rooter_payable_price, effective_margin
            )
            pack_list.append(
                {
                    "pack_id": pk.id,
                    "label": pk.label,
                    "denomination": pk.denomination,
                    "face_value": pk.face_value,
                    "rooter_payable_price": pk.rooter_payable_price,
                    "rooter_discount_percent": pk.discount_percent,
                    "margin_percent": effective_margin,
                    "customer_price": customer_price,
                    "in_stock": pk.in_stock,
                    "updated_at": pk.updated_at.isoformat() if pk.updated_at else None,
                }
            )

        stock_status = compute_product_stock_status(in_stock_cnt, oos_cnt, prod.allow_custom)

        return {
            "product_id": prod.id,
            "keyword": prod.keyword,
            "name": prod.name,
            "category": prod.category,
            "is_active": prod.is_active,
            "ui_drift_count": prod.ui_drift_count,
            "auto_paused_reason": prod.auto_paused_reason,
            "stock_status": stock_status,
            "is_out_of_stock": stock_status == "OUT_OF_STOCK",
            "in_stock_pack_count": in_stock_cnt,
            "out_of_stock_pack_count": oos_cnt,
            "allow_custom": prod.allow_custom,
            "min_custom": prod.min_custom,
            "max_custom": prod.max_custom,
            "requires_uid": prod.requires_uid,
            "uid_label": prod.uid_label,
            "is_topup_mode": prod.is_topup_mode,
            "margin_percent": effective_margin,
            "margin_is_custom_override": prod.margin_percent_override is not None,
            "last_synced_at": prod.last_synced_at.isoformat() if prod.last_synced_at else None,
            "packs": pack_list,
        }

    async def get_catalog_for_api(self, include_inactive: bool = False) -> dict:
        async with self.db.session_factory() as session:
            global_margin = await get_global_margin(session)
            stmt = select(CatalogProduct).order_by(
                CatalogProduct.category.asc(), CatalogProduct.name.asc()
            )
            if not include_inactive:
                stmt = stmt.where(CatalogProduct.is_active == True)  # noqa: E712
            products = (await session.execute(stmt)).scalars().all()

            items = [await self._serialize_product(session, p, global_margin) for p in products]

        sync_info = await self.get_sync_status()
        return {
            "global_margin_percent": global_margin,
            "sync_status": sync_info,
            "products": items,
        }

    async def get_product_for_api(self, product_ref: str) -> Optional[dict]:
        async with self.db.session_factory() as session:
            global_margin = await get_global_margin(session)
            prod = None
            if str(product_ref).isdigit():
                prod = await session.get(CatalogProduct, int(product_ref))
            if prod is None:
                res = await session.execute(
                    select(CatalogProduct).where(
                        CatalogProduct.keyword == str(product_ref).strip().lower()
                    )
                )
                prod = res.scalar_one_or_none()
            if prod is None:
                return None
            return await self._serialize_product(session, prod, global_margin)

    async def get_prices_for_api(self) -> dict:
        catalog = await self.get_catalog_for_api(include_inactive=False)
        price_list = []
        for prod in catalog["products"]:
            price_list.append(
                {
                    "product_id": prod["product_id"],
                    "keyword": prod["keyword"],
                    "name": prod["name"],
                    "category": prod["category"],
                    "stock_status": prod["stock_status"],
                    "is_out_of_stock": prod["is_out_of_stock"],
                    "in_stock_pack_count": prod["in_stock_pack_count"],
                    "out_of_stock_pack_count": prod["out_of_stock_pack_count"],
                    "margin_percent": prod["margin_percent"],
                    "allow_custom": prod["allow_custom"],
                    "requires_uid": prod["requires_uid"],
                    "uid_label": prod["uid_label"],
                    "last_synced_at": prod["last_synced_at"],
                    "packs": [
                        {
                            "pack_id": pk["pack_id"],
                            "label": pk["label"],
                            "denomination": pk["denomination"],
                            "face_value": pk["face_value"],
                            "rooter_payable_price": pk["rooter_payable_price"],
                            "rooter_discount_percent": pk["rooter_discount_percent"],
                            "customer_price": pk["customer_price"],
                            "in_stock": pk["in_stock"],
                        }
                        for pk in prod["packs"]
                    ],
                }
            )
        return {
            "global_margin_percent": catalog["global_margin_percent"],
            "sync_status": catalog["sync_status"],
            "prices": price_list,
        }

    async def resolve_order_pricing(
        self,
        keyword: str,
        requested_value: str,
        is_custom: bool,
        pack_label: Optional[str] = None,
        pack_id: Optional[int] = None,
    ) -> dict:
        """Server-side authoritative price calculation for incoming website/exchange orders."""
        async with self.db.session_factory() as session:
            res = await session.execute(
                select(CatalogProduct).where(
                    CatalogProduct.keyword == keyword.strip().lower(),
                    CatalogProduct.is_active == True,  # noqa: E712
                )
            )
            prod = res.scalar_one_or_none()
            if prod is None:
                raise ValueError(f"Unknown or inactive product keyword: {keyword}")

            effective_margin = await resolve_effective_margin(
                session, prod.margin_percent_override
            )

            if is_custom:
                if not prod.allow_custom:
                    raise ValueError(f"Custom amount is not enabled for {prod.name}")
                try:
                    val_num = float(str(requested_value).strip())
                except ValueError:
                    raise ValueError("Custom amount must be numeric")
                if not val_num.is_integer():
                    raise ValueError("Custom amount must be a whole integer")
                min_c = prod.min_custom if prod.min_custom is not None else 10.0
                max_c = prod.max_custom if prod.max_custom is not None else 10000.0
                if val_num < min_c or val_num > max_c:
                    raise ValueError(f"Custom amount must be between ₹{int(min_c)} and ₹{int(max_c)}")

                rooter_cost = round(val_num, 2)
                customer_price, net_profit = calculate_customer_price(rooter_cost, effective_margin)
                return {
                    "product_name": prod.name,
                    "product_keyword": prod.keyword,
                    "requires_uid": prod.requires_uid,
                    "pack_label": f"Custom ₹{int(val_num)}",
                    "target_value": str(int(val_num)),
                    "rooter_payable_price": rooter_cost,
                    "margin_percent": effective_margin,
                    "customer_price": customer_price,
                    "net_profit": net_profit,
                }

            packs = (
                await session.execute(
                    select(CatalogPack).where(CatalogPack.product_id == prod.id)
                )
            ).scalars().all()

            matched_pack = None
            req_clean = str(requested_value).strip()
            try:
                req_float = round(float(req_clean), 2)
            except ValueError:
                req_float = None

            # 1. Preferred exact lookup by pack_id (zero ambiguity for NestJS)
            if pack_id is not None:
                matched_pack = next((pk for pk in packs if pk.id == int(pack_id)), None)

            # 2. Fallback by exact pack_label
            if matched_pack is None and pack_label:
                lbl_lower = pack_label.strip().lower()
                for pk in packs:
                    if pk.label.strip().lower() == lbl_lower:
                        matched_pack = pk
                        break

            # 3. Fallback by exact payable price or face value
            if matched_pack is None and req_float is not None:
                for pk in packs:
                    if abs(pk.rooter_payable_price - req_float) < 0.01:
                        matched_pack = pk
                        break
                if matched_pack is None:
                    for pk in packs:
                        if abs(pk.face_value - req_float) < 0.01:
                            matched_pack = pk
                            break

            if matched_pack is None:
                raise ValueError(
                    f"Requested pack '{pack_id or pack_label or requested_value}' not found in catalog for {prod.name}"
                )

            if not matched_pack.in_stock:
                raise ValueError(f"Pack '{matched_pack.label}' is currently Out of Stock")

            rooter_cost = round(matched_pack.rooter_payable_price, 2)
            customer_price, net_profit = calculate_customer_price(rooter_cost, effective_margin)
            return {
                "product_name": prod.name,
                "product_keyword": prod.keyword,
                "requires_uid": prod.requires_uid,
                "pack_label": matched_pack.label,
                "target_value": str(matched_pack.rooter_payable_price),
                "rooter_payable_price": rooter_cost,
                "margin_percent": effective_margin,
                "customer_price": customer_price,
                "net_profit": net_profit,
            }
