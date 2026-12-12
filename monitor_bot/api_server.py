import logging
import os
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from monitor_bot.core.pricing import (
    get_global_margin,
    set_global_margin,
    set_product_margin,
)
from monitor_bot.core.runtime import RuntimeServices, get_runtime
from monitor_bot.core.security import verify_api_secret
from monitor_bot.rooter_client import take_manual_screenshot

logger = logging.getLogger(__name__)


class CreateOrderRequest(BaseModel):
    external_order_id: str = Field(..., min_length=3, max_length=100)
    product_keyword: str = Field(..., min_length=2, max_length=120)
    amount: str = Field(..., min_length=1, max_length=64)
    pack_id: Optional[int] = Field(
        None,
        description="Preferred exact pack_id from /api/v1/prices (zero ambiguity).",
    )
    is_custom: bool = False
    pack_label: Optional[str] = None
    gaming_uid: Optional[str] = None
    payment_verified: bool = Field(
        ...,
        description="Must be true; NestJS backend must debit wallet before calling fulfillment.",
    )
    callback_url: Optional[str] = None
    idempotency_key: Optional[str] = None


class SetBalanceRequest(BaseModel):
    balance: float = Field(..., ge=0.0)
    note: str = "Updated via Admin API"


class CookieImportRequest(BaseModel):
    cookie_or_token: str = Field(
        ...,
        min_length=5,
        description="Raw user_auth token or Playwright/EditThisCookie JSON",
    )


class ToggleActiveRequest(BaseModel):
    is_active: bool


class SetMarginRequest(BaseModel):
    margin_percent: Optional[float] = Field(None, ge=0.0, le=50.0)
    product_keyword: Optional[str] = None


class PauseRequest(BaseModel):
    reason: str = "Paused via Admin API"


class ResolveManualReviewRequest(BaseModel):
    status: str = Field(..., description="COMPLETED or FAILED")
    code: Optional[str] = None
    pin: Optional[str] = None
    note: str = "Resolved via Admin API"
    refund_account_balance: bool = True


def create_api_app(runtime: Optional[RuntimeServices] = None) -> FastAPI:
    rt = runtime or get_runtime()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await rt.start()
        yield
        # Runner handles unified shutdown when running alongside optional Telegram bot

    app = FastAPI(
        title="Rooter Gift Card Fulfillment Engine API (V3)",
        version="3.0.0",
        lifespan=lifespan,
    )
    app.state.runtime = rt

    def require_website_auth(
        x_api_secret: Optional[str] = Header(None, alias="X-Api-Secret"),
        x_website_secret: Optional[str] = Header(None, alias="X-Website-Secret"),
    ):
        if not rt.config.website_api_secret:
            raise HTTPException(
                status_code=503,
                detail="WEBSITE_API_SECRET is not configured on server.",
            )
        provided = x_api_secret or x_website_secret
        if not verify_api_secret(provided, rt.config.website_api_secret):
            raise HTTPException(status_code=403, detail="Invalid website API secret.")

    def require_admin_auth(
        x_admin_secret: Optional[str] = Header(None, alias="X-Admin-Secret"),
    ):
        expected = rt.config.admin_api_secret or rt.config.website_api_secret
        if not expected:
            raise HTTPException(
                status_code=503,
                detail="ADMIN_API_SECRET is not configured on server.",
            )
        if not verify_api_secret(x_admin_secret, expected):
            raise HTTPException(status_code=403, detail="Invalid admin API secret.")

    # =========================
    # WEBSITE STOREFRONT API (v1)
    # =========================

    @app.get("/api/v1/health")
    async def health():
        paused, pause_reason = await rt.account_manager.is_purchases_paused()
        accounts = await rt.account_manager.list_accounts_summary()
        healthy_count = sum(1 for a in accounts if a["is_active"] and a["is_healthy"])
        sync_status = await rt.catalog_sync.get_sync_status()
        unacked_alerts = await rt.notifier.list_alerts(unacknowledged_only=True, limit=50)
        return {
            "status": "ok",
            "version": "3.0.0",
            "mode": "DRY_RUN" if rt.config.dry_run else "LIVE",
            "purchases_paused": paused,
            "pause_reason": pause_reason,
            "accounts_total": len(accounts),
            "accounts_healthy": healthy_count,
            "catalog_sync_stale": sync_status["is_stale"],
            "last_sync_at": sync_status["last_successful_sync_at"],
            "unacknowledged_alerts": len(unacked_alerts),
        }

    @app.get("/api/v1/catalog")
    async def get_catalog():
        return await rt.catalog_sync.get_catalog_for_api()

    @app.get("/api/v1/catalog/{product_id}")
    async def get_catalog_product(product_id: str):
        item = await rt.catalog_sync.get_product_for_api(product_id)
        if not item:
            raise HTTPException(status_code=404, detail="Product not found")
        return item

    @app.get("/api/v1/prices")
    async def get_prices():
        return await rt.catalog_sync.get_prices_for_api()

    @app.post("/api/v1/orders", dependencies=[Depends(require_website_auth)])
    async def create_order(
        payload: CreateOrderRequest,
        idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    ):
        if not payload.payment_verified:
            raise HTTPException(
                status_code=400,
                detail="Payment must be verified by website backend before requesting fulfillment.",
            )

        effective_idem = (
            idempotency_key or payload.idempotency_key or payload.external_order_id
        ).strip()

        try:
            order_data, created_new = await rt.order_engine.create_order(
                external_order_id=payload.external_order_id,
                idempotency_key=effective_idem,
                product_keyword=payload.product_keyword,
                requested_value=payload.amount,
                is_custom=payload.is_custom,
                pack_label=payload.pack_label,
                pack_id=payload.pack_id,
                gaming_uid=payload.gaming_uid,
                callback_url=payload.callback_url,
                source="WEBSITE",
            )
            return {
                "accepted": True,
                "duplicate": not created_new,
                "order": order_data,
            }
        except PermissionError as e:
            raise HTTPException(status_code=503, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/api/v1/orders/{order_id}", dependencies=[Depends(require_website_auth)])
    async def get_order(order_id: str):
        order_data = await rt.order_engine.get_order(
            order_ref=order_id,
            include_secrets=True,
            mark_exchange_received=True,
        )
        if not order_data:
            raise HTTPException(status_code=404, detail="Order not found")
        return order_data

    # =========================
    # WEBSITE ADMIN PANEL API (v1)
    # =========================

    @app.get("/api/v1/admin/accounts", dependencies=[Depends(require_admin_auth)])
    async def admin_list_accounts():
        paused, pause_reason = await rt.account_manager.is_purchases_paused()
        return {
            "purchases_paused": paused,
            "pause_reason": pause_reason,
            "accounts": await rt.account_manager.list_accounts_summary(),
        }

    @app.post(
        "/api/v1/admin/accounts/{account_id}/balance",
        dependencies=[Depends(require_admin_auth)],
    )
    async def admin_set_balance(account_id: int, payload: SetBalanceRequest):
        acc = await rt.account_manager.set_account_balance(
            account_id=account_id,
            new_balance=payload.balance,
            note=payload.note,
        )
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found")
        return {
            "ok": True,
            "account_id": acc.id,
            "balance": acc.balance,
            "available_balance": acc.available_balance,
        }

    @app.post(
        "/api/v1/admin/accounts/{account_id}/cookie",
        dependencies=[Depends(require_admin_auth)],
    )
    async def admin_import_cookie(account_id: int, payload: CookieImportRequest):
        res = await rt.account_manager.import_cookie_for_account(
            account_id=account_id,
            raw_input=payload.cookie_or_token,
        )
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("error") or res.get("message"))
        return res

    @app.post(
        "/api/v1/admin/accounts/{account_id}/logout",
        dependencies=[Depends(require_admin_auth)],
    )
    async def admin_logout_account(account_id: int):
        ok = await rt.account_manager.clear_account_session(account_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Account not found")
        return {"ok": True, "account_id": account_id}

    @app.patch(
        "/api/v1/admin/accounts/{account_id}",
        dependencies=[Depends(require_admin_auth)],
    )
    async def admin_toggle_account(account_id: int, payload: ToggleActiveRequest):
        acc = await rt.account_manager.set_account_active(account_id, payload.is_active)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found")
        return {"ok": True, "account_id": acc.id, "is_active": acc.is_active}

    @app.post(
        "/api/v1/admin/accounts/{account_id}/health-check",
        dependencies=[Depends(require_admin_auth)],
    )
    async def admin_health_check(account_id: int):
        res = await rt.account_manager.refresh_account_health(account_id)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=res.get("error", "Account not found"))
        return res

    @app.post(
        "/api/v1/admin/accounts/health-check-all",
        dependencies=[Depends(require_admin_auth)],
    )
    async def admin_health_check_all():
        results = []
        for aid in range(1, rt.config.max_accounts + 1):
            results.append(await rt.account_manager.refresh_account_health(aid))
        return {"ok": True, "results": results}

    @app.post(
        "/api/v1/admin/accounts/{account_id}/screenshot",
        dependencies=[Depends(require_admin_auth)],
    )
    async def admin_account_screenshot(account_id: int):
        try:
            spath = await rt.account_manager.get_session_path(account_id)
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        ok, img_path, err = await take_manual_screenshot(spath)
        if not ok or not img_path or not os.path.exists(img_path):
            raise HTTPException(status_code=500, detail=err or "Screenshot failed")
        return FileResponse(img_path, media_type="image/png")

    @app.get("/api/v1/admin/catalog", dependencies=[Depends(require_admin_auth)])
    async def admin_full_catalog():
        """Returns ALL products including UI-drift auto-paused/inactive ones."""
        return await rt.catalog_sync.get_catalog_for_api(include_inactive=True)

    @app.get("/api/v1/admin/stock", dependencies=[Depends(require_admin_auth)])
    async def admin_stock_report():
        return await rt.catalog_sync.get_stock_report()

    @app.post("/api/v1/admin/sync", dependencies=[Depends(require_admin_auth)])
    async def admin_trigger_sync(keyword: Optional[str] = Query(None)):
        if keyword:
            return await rt.catalog_sync.sync_single_product(keyword)
        return await rt.catalog_sync.sync_all_products(trigger="admin_api")

    @app.patch(
        "/api/v1/admin/products/{keyword}",
        dependencies=[Depends(require_admin_auth)],
    )
    async def admin_toggle_product(keyword: str, payload: ToggleActiveRequest):
        res = await rt.catalog_sync.set_product_active(keyword, payload.is_active)
        if not res:
            raise HTTPException(status_code=404, detail="Product not found")
        return {"ok": True, "product": res}

    @app.get("/api/v1/admin/orders", dependencies=[Depends(require_admin_auth)])
    async def admin_list_orders(
        status: Optional[str] = Query(None),
        limit: int = Query(25, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ):
        orders = await rt.order_engine.list_recent_orders(
            limit=limit, status=status, offset=offset
        )
        return {"orders": orders, "count": len(orders)}

    @app.get("/api/v1/admin/orders/{order_id}", dependencies=[Depends(require_admin_auth)])
    async def admin_get_order(order_id: str):
        order_data = await rt.order_engine.get_order(
            order_ref=order_id,
            include_secrets=True,
            mark_exchange_received=False,
        )
        if not order_data:
            raise HTTPException(status_code=404, detail="Order not found")
        return order_data

    @app.get(
        "/api/v1/admin/orders/{order_id}/screenshot",
        dependencies=[Depends(require_admin_auth)],
    )
    async def admin_order_screenshot(order_id: str):
        order_data = await rt.order_engine.get_order(
            order_ref=order_id,
            include_secrets=False,
            mark_exchange_received=False,
        )
        if not order_data:
            raise HTTPException(status_code=404, detail="Order not found")
        shot = order_data.get("screenshot_path")
        if not shot or not os.path.exists(shot):
            raise HTTPException(status_code=404, detail="Screenshot not available")
        return FileResponse(shot, media_type="image/png")

    @app.get("/api/v1/admin/stats", dependencies=[Depends(require_admin_auth)])
    async def admin_stats(days: int = Query(14, ge=1, le=90)):
        return await rt.order_engine.get_analytics_stats(days=days)

    @app.get("/api/v1/admin/alerts", dependencies=[Depends(require_admin_auth)])
    async def admin_list_alerts(
        unacknowledged_only: bool = Query(True),
        limit: int = Query(50, ge=1, le=200),
    ):
        alerts = await rt.notifier.list_alerts(
            unacknowledged_only=unacknowledged_only, limit=limit
        )
        return {"alerts": alerts, "count": len(alerts)}

    @app.post(
        "/api/v1/admin/alerts/{alert_id}/ack",
        dependencies=[Depends(require_admin_auth)],
    )
    async def admin_ack_alert(alert_id: int):
        ok = await rt.notifier.acknowledge_alert(alert_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Alert not found")
        return {"ok": True, "alert_id": alert_id}

    @app.post("/api/v1/admin/pause", dependencies=[Depends(require_admin_auth)])
    async def admin_pause(payload: PauseRequest):
        await rt.account_manager.set_purchases_paused(True, reason=payload.reason)
        return {"ok": True, "purchases_paused": True, "reason": payload.reason}

    @app.post("/api/v1/admin/resume", dependencies=[Depends(require_admin_auth)])
    async def admin_resume():
        resumed = await rt.order_engine.resume_paused_orders()
        return {"ok": True, "purchases_paused": False, "resumed_orders": resumed}

    @app.get("/api/v1/admin/margin", dependencies=[Depends(require_admin_auth)])
    async def admin_get_margin():
        async with rt.db.session_factory() as session:
            return {"global_margin_percent": await get_global_margin(session)}

    @app.post("/api/v1/admin/margin", dependencies=[Depends(require_admin_auth)])
    async def admin_set_margin(payload: SetMarginRequest):
        async with rt.db.session_factory() as session:
            try:
                if payload.product_keyword:
                    prod = await set_product_margin(
                        session, payload.product_keyword, payload.margin_percent
                    )
                    if not prod:
                        raise HTTPException(status_code=404, detail="Product keyword not found")
                    return {
                        "ok": True,
                        "product_keyword": prod.keyword,
                        "margin_percent_override": prod.margin_percent_override,
                    }
                if payload.margin_percent is None:
                    raise HTTPException(
                        status_code=400, detail="margin_percent is required for global margin"
                    )
                val = await set_global_margin(session, payload.margin_percent)
                return {"ok": True, "global_margin_percent": val}
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))

    @app.post(
        "/api/v1/admin/orders/{order_id}/retry-webhook",
        dependencies=[Depends(require_admin_auth)],
    )
    async def admin_retry_webhook(order_id: str):
        res = await rt.order_engine.retry_webhook(order_id)
        if not res.get("ok") and res.get("error") == "Order not found":
            raise HTTPException(status_code=404, detail="Order not found")
        if not res.get("ok") and res.get("error"):
            raise HTTPException(status_code=400, detail=res["error"])
        return res

    @app.post(
        "/api/v1/admin/orders/{order_id}/resolve",
        dependencies=[Depends(require_admin_auth)],
    )
    async def admin_resolve_order(order_id: str, payload: ResolveManualReviewRequest):
        try:
            updated = await rt.order_engine.resolve_manual_review(
                order_ref=order_id,
                new_status=payload.status,
                code=payload.code,
                pin=payload.pin,
                note=payload.note,
                refund_account_balance=payload.refund_account_balance,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if not updated:
            raise HTTPException(status_code=404, detail="Order not found")
        return {"ok": True, "order": updated}

    return app
