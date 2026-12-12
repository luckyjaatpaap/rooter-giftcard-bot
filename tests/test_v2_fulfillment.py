import asyncio
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet

from monitor_bot.api_server import create_api_app
from monitor_bot.config import Config
from monitor_bot.core.database import Order
from monitor_bot.core.pricing import (
    calculate_customer_price,
    calculate_net_profit,
    get_global_margin,
    set_global_margin,
    set_product_margin,
)
from monitor_bot.core.runtime import RuntimeServices
from monitor_bot.core.security import (
    SecretCipher,
    sign_webhook_payload,
    validate_webhook_url,
    verify_webhook_signature,
)


class FakeNotifier:
    """Captures alerts and live-updating order card edits without hitting Telegram API."""

    def __init__(self):
        self.alerts: list[str] = []
        self.sent_cards: list[tuple[int, str]] = []
        self.edited_cards: list[tuple[int, str]] = []
        self.photos: list[tuple[str, str]] = []
        self._msg_counter = 100

    async def send_alert(self, text: str, **_kwargs):
        self.alerts.append(text)

    async def send_order_card(self, text: str) -> list[tuple[int, int]]:
        self._msg_counter += 1
        mid = self._msg_counter
        self.sent_cards.append((mid, text))
        return [(999999, mid)]

    async def edit_order_card(self, messages: list[tuple[int, int]], text: str):
        for _chat_id, mid in messages:
            self.edited_cards.append((mid, text))

    async def send_photo_to_admins(self, photo_path: str, caption: str = ""):
        self.photos.append((photo_path, caption))

    async def list_alerts(self, unacknowledged_only: bool = False, limit: int = 50):
        return []

    async def acknowledge_alert(self, alert_id: int) -> bool:
        return True


def _make_test_config(
    tmp_path: Path,
    dry_run: bool = False,
    enable_telegram_bot: bool = False,
) -> Config:
    data_dir = tmp_path / "data"
    sessions_dir = data_dir / "sessions"
    data_dir.mkdir(parents=True, exist_ok=True)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    db_file = data_dir / "test.db"
    return Config(
        telegram_bot_token="123456:TEST_TOKEN" if enable_telegram_bot else "",
        allowed_user_id="999999" if enable_telegram_bot else "",
        rooter_base_url="https://shop.rooter.gg",
        dry_run=dry_run,
        data_dir=str(data_dir),
        database_url=f"sqlite+aiosqlite:///{db_file.as_posix()}",
        sessions_dir=str(sessions_dir),
        max_accounts=5,
        website_api_secret="test_web_secret_123",
        admin_api_secret="test_admin_secret_456",
        voucher_encryption_key=Fernet.generate_key().decode("utf-8"),
        default_margin_percent=0.0,
        catalog_sync_interval_minutes=60,
        price_tolerance_inr=0.5,
        strict_topup_manual_review=True,
        api_host="127.0.0.1",
        api_port=8000,
        enable_telegram_bot=enable_telegram_bot,
        webhook_signing_secret="test_hmac_secret_789",
        allowed_webhook_hosts=("backend", "localhost", "127.0.0.1"),
        ui_drift_alert_threshold=2,
        account_cooldown_seconds=120,
        account_max_consecutive_failures=2,
    )


async def _setup_funded_accounts(rt: RuntimeServices, balances: dict[int, float]):
    for acc_id, bal in balances.items():
        path = Path(await rt.account_manager.get_session_path(acc_id))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"cookies": [], "origins": []}', encoding="utf-8")
        await rt.account_manager.backup_session_to_db(
            account_id=acc_id,
            wallet_balance=bal,
            is_healthy=True,
            health_note="Healthy test session",
        )


def test_flexible_margin_pricing_and_overrides(tmp_path):
    async def _run():
        cfg = _make_test_config(tmp_path)
        rt = RuntimeServices(cfg)
        rt.notifier = FakeNotifier()
        await rt.db.init()
        await rt.catalog_sync.seed_from_json()

        try:
            async with rt.db.session_factory() as session:
                assert await get_global_margin(session) == 0.0
                assert calculate_customer_price(100.0, 0.0) == (100.0, 0.0)

                await set_global_margin(session, 1.0)
                assert await get_global_margin(session) == 1.0
                assert calculate_customer_price(100.0, 1.0) == (101.0, 1.0)
                assert calculate_customer_price(67.5, 2.0) == (68.85, 1.35)
                assert calculate_customer_price(99.95, 1.5) == (101.45, 1.5)
                assert calculate_net_profit(101.45, 99.95) == 1.5

                prod = await set_product_margin(session, "bgmi-uc-purchase", 2.5)
                assert prod is not None
                assert prod.margin_percent_override == 2.5

            bgmi_api = await rt.catalog_sync.get_product_for_api("bgmi-uc-purchase")
            flipkart_api = await rt.catalog_sync.get_product_for_api("flipkart-gift-cards")
            assert bgmi_api["margin_percent"] == 2.5
            assert flipkart_api["margin_percent"] == 1.0

            async with rt.db.session_factory() as session:
                await set_product_margin(session, "bgmi-uc-purchase", None)
            bgmi_reset = await rt.catalog_sync.get_product_for_api("bgmi-uc-purchase")
            assert bgmi_reset["margin_percent"] == 1.0
        finally:
            await rt.db.close()

    asyncio.run(_run())


def test_encryption_hmac_and_ssrf_guard(tmp_path):
    key1 = Fernet.generate_key().decode("utf-8")
    key2 = Fernet.generate_key().decode("utf-8")
    c1 = SecretCipher(key1, tmp_path / "k1")
    c2 = SecretCipher(key2, tmp_path / "k2")

    enc = c1.encrypt("ABCD-1234-EFGH-5678")
    assert enc is not None and "ABCD" not in enc
    assert c1.decrypt(enc) == "ABCD-1234-EFGH-5678"
    assert c2.decrypt(enc) is None

    # HMAC-SHA256 signing & replay verification
    raw = b'{"order_id":"ORD_1","status":"COMPLETED"}'
    ts, sig = sign_webhook_payload(raw, "hmac_secret_xyz")
    assert sig.startswith("sha256=")
    assert verify_webhook_signature(raw, "hmac_secret_xyz", ts, sig) is True
    assert verify_webhook_signature(raw, "wrong_secret", ts, sig) is False
    assert verify_webhook_signature(raw, "hmac_secret_xyz", "1000000000", sig) is False

    # SSRF allowlist guard
    assert validate_webhook_url("http://backend:3000/cb", ("backend",)) == "http://backend:3000/cb"
    try:
        validate_webhook_url("http://169.254.169.254/latest/meta-data", ())
        assert False, "Metadata URL must be blocked"
    except ValueError:
        pass
    try:
        validate_webhook_url("https://evil.example.com/hook", ("backend", "localhost"))
        assert False, "Unlisted host must be blocked"
    except ValueError:
        pass


def test_five_accounts_priority_exhaustion_alert_and_auto_pause(tmp_path):
    async def _run():
        cfg = _make_test_config(tmp_path)
        rt = RuntimeServices(cfg)
        notifier = FakeNotifier()
        rt.notifier = notifier
        await rt.db.init()

        try:
            await _setup_funded_accounts(rt, {1: 50.0, 2: 50.0, 3: 50.0, 4: 50.0, 5: 500.0})

            acc, code = await rt.account_manager.allocate_account_for_order(
                order_id="ORD_TEST_1",
                required_amount=100.0,
                alert_callback=notifier.send_alert,
            )
            assert code == "OK"
            assert acc is not None and acc.id == 5
            assert any("Accounts 1–4 Exhausted" in a for a in notifier.alerts)

            await rt.account_manager.finalize_account_order(
                account_id=5,
                order_id="ORD_TEST_1",
                reserved_amount=100.0,
                actual_spent=100.0,
                outcome="COMPLETED",
            )
            acc5 = await rt.account_manager.get_account(5)
            assert acc5.balance == 400.0
            assert acc5.reserved_balance == 0.0
            assert acc5.is_busy is False

            acc_none, code2 = await rt.account_manager.allocate_account_for_order(
                order_id="ORD_TEST_2",
                required_amount=1000.0,
                alert_callback=notifier.send_alert,
            )
            assert acc_none is None
            assert code2 == "ALL_ACCOUNTS_EXHAUSTED_PAUSED"
            paused, _ = await rt.account_manager.is_purchases_paused()
            assert paused is True
            assert any("ALL 5 ACCOUNTS EXHAUSTED" in a for a in notifier.alerts)
        finally:
            await rt.db.close()

    asyncio.run(_run())


def test_api_auth_idempotency_concurrent_fulfillment_and_live_telegram_edit(tmp_path):
    async def _run():
        cfg = _make_test_config(tmp_path, dry_run=False)
        rt = RuntimeServices(cfg)
        notifier = FakeNotifier()
        rt.notifier = notifier
        rt.order_engine.notifier = notifier
        await rt.db.init()
        await rt.catalog_sync.seed_from_json()

        async with rt.db.session_factory() as session:
            await set_global_margin(session, 1.0)

        await _setup_funded_accounts(
            rt, {1: 2000.0, 2: 2000.0, 3: 2000.0, 4: 2000.0, 5: 2000.0}
        )

        async def fake_purchase(**kwargs):
            await asyncio.sleep(0.15)
            return {
                "success": True,
                "status": "COMPLETED",
                "delivery_type": "VOUCHER",
                "code": f"VCHR-{kwargs['order_ref'][-6:]}",
                "pin": "987654",
                "payable_price": kwargs["expected_payable_price"],
                "provider_order_id": "RTR_998877",
                "duration_seconds": 4.2,
                "screenshot_path": None,
            }

        rt.order_engine.start_workers()
        api_app = create_api_app(rt)
        web_headers = {"X-Api-Secret": "test_web_secret_123"}

        try:
            with patch("monitor_bot.core.order_engine.purchase_product", side_effect=fake_purchase):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=api_app),
                    base_url="http://test",
                ) as client:
                    # 1. Reject unauthorized call
                    r_unauth = await client.post(
                        "/api/v1/orders",
                        json={
                            "external_order_id": "EX_NOAUTH",
                            "product_keyword": "flipkart-gift-cards",
                            "amount": "100",
                            "payment_verified": True,
                        },
                    )
                    assert r_unauth.status_code == 403

                    # 2. Reject unverified payment
                    r_unpaid = await client.post(
                        "/api/v1/orders",
                        headers=web_headers,
                        json={
                            "external_order_id": "EX_UNPAID",
                            "product_keyword": "flipkart-gift-cards",
                            "amount": "100",
                            "payment_verified": False,
                        },
                    )
                    assert r_unpaid.status_code == 400

                    # 3. Idempotency: duplicate submission returns same order, no double buy
                    payload = {
                        "external_order_id": "EX_IDEM_1",
                        "product_keyword": "flipkart-gift-cards",
                        "amount": "100",
                        "payment_verified": True,
                    }
                    r1 = await client.post(
                        "/api/v1/orders",
                        headers={**web_headers, "Idempotency-Key": "IDEM_KEY_1"},
                        json=payload,
                    )
                    r2 = await client.post(
                        "/api/v1/orders",
                        headers={**web_headers, "Idempotency-Key": "IDEM_KEY_1"},
                        json=payload,
                    )
                    assert r1.status_code == 200 and r1.json()["duplicate"] is False
                    assert r2.status_code == 200 and r2.json()["duplicate"] is True
                    assert r1.json()["order"]["order_id"] == r2.json()["order"]["order_id"]
                    assert r1.json()["order"]["customer_price"] == 101.0

                    # 4. Submit 4 more orders concurrently (total 5 across accounts)
                    await asyncio.gather(
                        *[
                            client.post(
                                "/api/v1/orders",
                                headers={**web_headers, "Idempotency-Key": f"IDEM_CONC_{i}"},
                                json={
                                    "external_order_id": f"EX_CONC_{i}",
                                    "product_keyword": "flipkart-gift-cards",
                                    "amount": "100",
                                    "payment_verified": True,
                                },
                            )
                            for i in range(4)
                        ]
                    )

                    for _ in range(40):
                        res = await client.get("/api/v1/orders/EX_IDEM_1", headers=web_headers)
                        if res.json()["status"] == "COMPLETED":
                            break
                        await asyncio.sleep(0.1)

                    final_order = (
                        await client.get("/api/v1/orders/EX_IDEM_1", headers=web_headers)
                    ).json()
                    await asyncio.sleep(0.15)

                    assert final_order["status"] == "COMPLETED"
                    assert final_order["code"].startswith("VCHR-")
                    assert final_order["pin"] == "987654"
                    assert final_order["net_profit"] == 1.0

                    async with rt.db.session_factory() as session:
                        db_row = await session.get(Order, final_order["order_id"])
                        assert db_row.encrypted_code is not None
                        assert final_order["code"] not in db_row.encrypted_code

                    assert len(notifier.sent_cards) >= 5
                    assert any(
                        "ORDER DELIVERED!" in txt
                        and "Delivery Time:" in txt
                        and "Received by Exchange" in txt
                        for _mid, txt in notifier.edited_cards
                    )
        finally:
            await rt.order_engine.stop_workers()
            await rt.db.close()

    asyncio.run(_run())


def test_v3_headless_admin_apis_ui_drift_and_manual_review_hold_refund(tmp_path):
    async def _run():
        cfg = _make_test_config(tmp_path, dry_run=False, enable_telegram_bot=False)
        rt = RuntimeServices(cfg)
        await rt.db.init()
        await rt.catalog_sync.seed_from_json()
        await _setup_funded_accounts(rt, {1: 1000.0, 2: 1000.0})

        api_app = create_api_app(rt)
        web_hdrs = {"X-Api-Secret": "test_web_secret_123"}
        web_alias_hdrs = {"X-Website-Secret": "test_web_secret_123"}
        admin_hdrs = {"X-Admin-Secret": "test_admin_secret_456"}

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api_app),
                base_url="http://test",
            ) as client:
                # 1. Health & all 34 verified catalog products present
                h = await client.get("/api/v1/health")
                assert h.status_code == 200 and h.json()["version"] == "3.0.0"

                prices = (await client.get("/api/v1/prices")).json()
                kws = {p["keyword"] for p in prices["prices"]}
                assert len(kws) == 34
                for brand_kw in (
                    "zomato-gift-cards", "nykaa-gift-cards", "uber-gift-cards",
                    "youtube-premium", "spotify-premium", "jiohotstar-subscription",
                    "playstation-gift-cards", "steam-wallet-gift-card", "xbox-game-pass",
                    "roblox-gift-cards", "pokemon-go-pokecoins", "kfc-gift-cards",
                    "ajio-gift-cards", "croma-gift-cards", "reliance-digital-gift-cards",
                    "v-mart-gift-cards", "reliance-trends-gift-cards", "mamaearth-gift-cards",
                    "pantaloons-gift-cards",
                ):
                    assert brand_kw in kws, f"Missing brand: {brand_kw}"

                # 2. X-Website-Secret alias passes auth
                r_alias = await client.get("/api/v1/orders/NON_EXISTENT", headers=web_alias_hdrs)
                assert r_alias.status_code == 404

                # 3. UI Drift auto-pauses ONLY zomato-gift-cards & records persisted SystemAlert
                await rt.catalog_sync.record_ui_drift_signal("zomato-gift-cards", "0 packs on HTTP 200")
                await rt.catalog_sync.record_ui_drift_signal("zomato-gift-cards", "0 packs on HTTP 200")

                alerts_resp = (await client.get("/api/v1/admin/alerts", headers=admin_hdrs)).json()
                assert any(
                    a["alert_type"] == "UI_DRIFT" and a["product_keyword"] == "zomato-gift-cards"
                    for a in alerts_resp["alerts"]
                )
                alert_id = alerts_resp["alerts"][0]["id"]
                ack = await client.post(f"/api/v1/admin/alerts/{alert_id}/ack", headers=admin_hdrs)
                assert ack.status_code == 200

                # Admin full catalog shows inactive/paused product; re-enabling clears drift count
                full_cat = (await client.get("/api/v1/admin/catalog", headers=admin_hdrs)).json()
                zmt = next(p for p in full_cat["products"] if p["keyword"] == "zomato-gift-cards")
                assert zmt["is_active"] is False

                re_en = await client.patch(
                    "/api/v1/admin/products/zomato-gift-cards",
                    headers=admin_hdrs,
                    json={"is_active": True},
                )
                assert re_en.status_code == 200 and re_en.json()["product"]["is_active"] is True

                # 4. MANUAL_REVIEW -> FAILED refunds held cost back to Rooter account ledger!
                async def fake_ambiguous(**kwargs):
                    return {
                        "success": False,
                        "status": "MANUAL_REVIEW",
                        "needs_manual_review": True,
                        "delivery_type": "VOUCHER",
                        "payable_price": 250.0,
                        "provider_order_id": "MO_HOLD_99",
                        "duration_seconds": 7.5,
                        "error_code": "MANUAL_REVIEW_REQUIRED",
                        "error": "Ambiguous receipt",
                    }

                rt.order_engine.start_workers()
                with patch("monitor_bot.core.order_engine.purchase_product", side_effect=fake_ambiguous):
                    c_resp = await client.post(
                        "/api/v1/orders",
                        headers=web_hdrs,
                        json={
                            "external_order_id": "EX_HOLD_REFUND_1",
                            "product_keyword": "zomato-gift-cards",
                            "amount": "250",
                            "payment_verified": True,
                        },
                    )
                    assert c_resp.status_code == 200

                    for _ in range(30):
                        st = (await client.get("/api/v1/orders/EX_HOLD_REFUND_1", headers=web_hdrs)).json()["status"]
                        if st == "MANUAL_REVIEW":
                            break
                        await asyncio.sleep(0.1)

                acc1_held = await rt.account_manager.get_account(1)
                assert acc1_held.balance == 750.0

                res_fail = await client.post(
                    "/api/v1/admin/orders/EX_HOLD_REFUND_1/resolve",
                    headers=admin_hdrs,
                    json={"status": "FAILED", "note": "Verified Rooter did not charge"},
                )
                assert res_fail.status_code == 200
                acc1_restored = await rt.account_manager.get_account(1)
                assert acc1_restored.balance == 1000.0

                # 5. Admin Orders, Stats & Stock endpoints
                stats = (await client.get("/api/v1/admin/stats", headers=admin_hdrs)).json()
                assert stats["summary"]["failed_orders"] >= 1
                ord_list = (await client.get("/api/v1/admin/orders", headers=admin_hdrs)).json()
                assert ord_list["count"] >= 1
                stock = (await client.get("/api/v1/admin/stock", headers=admin_hdrs)).json()
                assert "in_stock" in stock and "paused_products" in stock
        finally:
            await rt.order_engine.stop_workers()
            await rt.db.close()

    asyncio.run(_run())


def test_crash_restart_recovery_moves_inflight_to_manual_review(tmp_path):
    async def _run():
        cfg = _make_test_config(tmp_path)
        rt = RuntimeServices(cfg)
        notifier = FakeNotifier()
        rt.notifier = notifier
        rt.order_engine.notifier = notifier
        await rt.db.init()

        try:
            async with rt.db.session_factory() as session:
                session.add(
                    Order(
                        id="ORD_CRASH_1",
                        external_order_id="EX_CRASH_1",
                        idempotency_key="IDEM_CRASH_1",
                        source="WEBSITE",
                        product_keyword="flipkart-gift-cards",
                        product_name="Flipkart Gift Cards",
                        requested_value="100",
                        status="PROCESSING",
                        account_id=1,
                        rooter_payable_price=100.0,
                        margin_percent=1.0,
                        customer_price=101.0,
                        net_profit=1.0,
                    )
                )
                session.add(
                    Order(
                        id="ORD_PEND_1",
                        external_order_id="EX_PEND_1",
                        idempotency_key="IDEM_PEND_1",
                        source="WEBSITE",
                        product_keyword="flipkart-gift-cards",
                        product_name="Flipkart Gift Cards",
                        requested_value="100",
                        status="PENDING",
                        account_id=None,
                        rooter_payable_price=100.0,
                        margin_percent=1.0,
                        customer_price=101.0,
                        net_profit=1.0,
                    )
                )
                await session.commit()

            await rt.order_engine.recover_on_startup()

            crashed = await rt.order_engine.get_order("EX_CRASH_1")
            pending = await rt.order_engine.get_order("EX_PEND_1")
            assert crashed["status"] == "MANUAL_REVIEW"
            assert crashed["error_code"] == "RESTART_RECOVERY_REVIEW"
            assert pending["status"] == "PENDING"
            assert rt.order_engine._queue.qsize() == 1
            assert any("Server Restart Recovery Alert" in a for a in notifier.alerts)
        finally:
            await rt.db.close()

    asyncio.run(_run())


def test_unit_price_stripping_new_brands_and_api_first_extractor():
    from monitor_bot.core.catalog_sync import compute_product_stock_status
    from monitor_bot.rooter_client import (
        _deep_extract_voucher_fields,
        is_product_option,
        make_option,
        validate_product_url,
    )

    bgmi = make_option("60 UC ₹75 (₹1.25/UC)")
    assert bgmi["payable_price_candidate"] == "75.0"
    assert bgmi["original_price_candidate"] == "75.0"
    assert bgmi["discount_percent"] == 0.0
    assert bgmi["stock_status"] == "IN STOCK"

    myntra = make_option("Rs. 250 ₹237.5 ₹250 -5%")
    assert myntra["payable_price_candidate"] == "237.5"
    assert myntra["original_price_candidate"] == "250.0"
    assert myntra["discount_percent"] == 5.0

    oos_pack = make_option("Rs 150 Wallet Code Fast Selling Out of Stock")
    assert oos_pack["stock_status"] == "OUT OF STOCK"
    assert "Out of Stock" not in oos_pack["denomination"]

    # New OTT / Gaming brands & query-param stripping
    assert validate_product_url("https://shop.rooter.gg/product/steam-wallet-gift-card?utm_so=") == "https://shop.rooter.gg/product/steam-wallet-gift-card"
    assert is_product_option("YouTube Premium 3 Months ₹459")
    assert is_product_option("550 PokeCoins ₹499")
    assert is_product_option("Xbox Game Pass Ultimate 1 Month ₹549")
    assert make_option("550 PokeCoins ₹499")["denomination"] == "550 PokeCoins"

    # API-First JSON extractor
    sample = {
        "data": {
            "uniqueOrderId": "MO_99887766_1122",
            "items": [{"voucherCode": "ZMT9988ABCD1234", "voucherPin": "445566"}],
        }
    }
    ext = _deep_extract_voucher_fields(sample)
    assert ext == {"order_id": "MO_99887766_1122", "code": "ZMT9988ABCD1234", "pin": "445566"}

    assert compute_product_stock_status(0, 5, allow_custom=False) == "OUT_OF_STOCK"
    assert compute_product_stock_status(3, 2, allow_custom=False) == "PARTIAL"
    assert compute_product_stock_status(4, 0, allow_custom=False) == "IN_STOCK"
