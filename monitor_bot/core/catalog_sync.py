import asyncio
import json
import logging
from datetime import timedelta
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


class CatalogSyncService:
    """Seeds catalog from giftcards.json and syncs live Rooter prices/stock every 60 minutes."""

    def __init__(
        self,
        db: Database,
        account_manager: AccountManager,
        config: Config,
        alert_callback: Optional[Callable[[str], Awaitable[Any]]] = None,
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

                        # Seed initial fallback packs until first live sync completes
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

        product_url = f"{self.config.rooter_base_url}/product/{keyword}"
        effective_storage = storage_path or await self._pick_sync_storage_path()

        try:
            live_data = await fetch_live_denominations(product_url, storage_path=effective_storage)
            all_options = live_data.get("all_options", [])
            in_stock_options = live_data.get("options", [])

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

                # Replace packs only if Rooter returned actual option data (avoid wiping on transient blank page)
                if all_options or in_stock_options:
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

            return {
                "ok": True,
                "keyword": keyword,
                "in_stock_count": len(in_stock_options),
                "total_packs": len(all_options) if all_options else len(in_stock_options),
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

            for kw in keywords:
                if self._stop_event.is_set():
                    break
                res = await self.sync_single_product(kw, storage_path=storage_path)
                if res.get("ok"):
                    synced += 1
                else:
                    failed += 1
                    errors.append(f"{kw}: {res.get('error', 'unknown')}")
                # Gentle delay to stay lightweight & avoid rate limits on Rooter
                await asyncio.sleep(1.2)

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
                "Catalog sync (%s) finished: %s (%d/%d ok, %d failed)",
                trigger,
                final_status,
                synced,
                len(keywords),
                failed,
            )

            if final_status == "FAILED" and self.alert_callback:
                await self.alert_callback(
                    f"⚠️ **Catalog Sync Failed ({trigger})**\n"
                    f"Synced: {synced}/{len(keywords)} | Failed: {failed}\n"
                    f"Reason: `{error_summary or 'Unknown'}`"
                )

            return {
                "ok": final_status in ("SUCCESS", "PARTIAL"),
                "status": final_status,
                "products_total": len(keywords),
                "products_synced": synced,
                "products_failed": failed,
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
        # Small startup delay so bot & API finish booting cleanly before first scan
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=20.0)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            try:
                # Only auto-run on boot if never synced or stale; then every 60 minutes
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
                from datetime import timezone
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
        for pk in packs:
            customer_price, net_profit = calculate_customer_price(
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

        return {
            "product_id": prod.id,
            "keyword": prod.keyword,
            "name": prod.name,
            "category": prod.category,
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

    async def get_catalog_for_api(self) -> dict:
        async with self.db.session_factory() as session:
            global_margin = await get_global_margin(session)
            products = (
                await session.execute(
                    select(CatalogProduct)
                    .where(CatalogProduct.is_active == True)  # noqa: E712
                    .order_by(CatalogProduct.category.asc(), CatalogProduct.name.asc())
                )
            ).scalars().all()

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
        catalog = await self.get_catalog_for_api()
        price_list = []
        for prod in catalog["products"]:
            price_list.append(
                {
                    "product_id": prod["product_id"],
                    "keyword": prod["keyword"],
                    "name": prod["name"],
                    "category": prod["category"],
                    "margin_percent": prod["margin_percent"],
                    "allow_custom": prod["allow_custom"],
                    "requires_uid": prod["requires_uid"],
                    "last_synced_at": prod["last_synced_at"],
                    "packs": [
                        {
                            "pack_id": pk["pack_id"],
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

            if pack_label:
                lbl_lower = pack_label.strip().lower()
                for pk in packs:
                    if pk.label.strip().lower() == lbl_lower:
                        matched_pack = pk
                        break

            if matched_pack is None and req_float is not None:
                for pk in packs:
                    if abs(pk.rooter_payable_price - req_float) < 0.01 or abs(pk.face_value - req_float) < 0.01:
                        matched_pack = pk
                        break

            if matched_pack is None:
                raise ValueError(
                    f"Requested pack '{pack_label or requested_value}' not found in catalog for {prod.name}"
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
