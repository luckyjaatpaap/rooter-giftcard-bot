import logging
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from monitor_bot.core.pricing import (
    get_global_margin,
    set_global_margin,
    set_product_margin,
)
from monitor_bot.core.runtime import RuntimeServices, get_runtime
from monitor_bot.core.security import verify_api_secret

logger = logging.getLogger(__name__)


class CreateOrderRequest(BaseModel):
    external_order_id: str = Field(..., min_length=3, max_length=100)
    product_keyword: str = Field(..., min_length=2, max_length=120)
    amount: str = Field(..., min_length=1, max_length=64)
    is_custom: bool = False
    pack_label: Optional[str] = None
    gaming_uid: Optional[str] = None
    payment_verified: bool = Field(
        ...,
        description="Must be true; website backend must verify payment before calling fulfillment.",
    )
    callback_url: Optional[str] = None
    idempotency_key: Optional[str] = None


class SetBalanceRequest(BaseModel):
    balance: float = Field(..., ge=0.0)
    note: str = "Updated via Admin API"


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


def create_api_app(runtime: Optional[RuntimeServices] = None) -> FastAPI:
    rt = runtime or get_runtime()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await rt.start()
        yield
        # Only shutdown here if running standalone via uvicorn; runner handles unified shutdown

    app = FastAPI(
        title="Rooter Gift Card Fulfillment API",
        version="2.0.0",
        lifespan=lifespan,
    )
    app.state.runtime = rt

    def require_website_auth(x_api_secret: Optional[str] = Header(None)):
        if not rt.config.website_api_secret:
            raise HTTPException(
                status_code=503,
                detail="WEBSITE_API_SECRET is not configured on server.",
            )
        if not verify_api_secret(x_api_secret, rt.config.website_api_secret):
            raise HTTPException(status_code=403, detail="Invalid website API secret.")

    def require_admin_auth(x_admin_secret: Optional[str] = Header(None)):
        expected = rt.config.admin_api_secret or rt.config.website_api_secret
        if not expected:
            raise HTTPException(
                status_code=503,
                detail="ADMIN_API_SECRET is not configured on server.",
            )
        if not verify_api_secret(x_admin_secret, expected):
            raise HTTPException(status_code=403, detail="Invalid admin API secret.")

    # =========================
    # PUBLIC / WEBSITE API (v1)
    # =========================

    @app.get("/api/v1/health")
    async def health():
        paused, pause_reason = await rt.account_manager.is_purchases_paused()
        accounts = await rt.account_manager.list_accounts_summary()
        healthy_count = sum(1 for a in accounts if a["is_active"] and a["is_healthy"])
        sync_status = await rt.catalog_sync.get_sync_status()
        return {
            "status": "ok",
            "mode": "DRY_RUN" if rt.config.dry_run else "LIVE",
            "purchases_paused": paused,
            "pause_reason": pause_reason,
            "accounts_total": len(accounts),
            "accounts_healthy": healthy_count,
            "catalog_sync_stale": sync_status["is_stale"],
            "last_sync_at": sync_status["last_successful_sync_at"],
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
    # ADMIN-ONLY ENDPOINTS (v1)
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
        "/api/v1/admin/accounts/{account_id}/health-check",
        dependencies=[Depends(require_admin_auth)],
    )
    async def admin_health_check(account_id: int):
        res = await rt.account_manager.refresh_account_health(account_id)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=res.get("error", "Account not found"))
        return res

    @app.post("/api/v1/admin/sync", dependencies=[Depends(require_admin_auth)])
    async def admin_trigger_sync():
        return await rt.catalog_sync.sync_all_products(trigger="admin_api")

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
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if not updated:
            raise HTTPException(status_code=404, detail="Order not found")
        return {"ok": True, "order": updated}

    return app


app = create_api_app()
