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
    get_global_margin,
    set_global_margin,
    set_product_margin,
)
from monitor_bot.core.runtime import RuntimeServices
from monitor_bot.core.security import SecretCipher


class FakeNotifier:
    """Captures Telegram alerts and live-updating order card edits without hitting Telegram API."""

    def __init__(self):
        self.alerts: list[str] = []
        self.sent_cards: list[tuple[int, str]] = []
        self.edited_cards: list[tuple[int, str]] = []
        self.photos: list[tuple[str, str]] = []
        self._msg_counter = 100

    async def send_alert(self, text: str):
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


def _make_test_config(tmp_path: Path, dry_run: bool = False) -> Config:
    data_dir = tmp_path / "data"
    sessions_dir = data_dir / "sessions"
    data_dir.mkdir(parents=True, exist_ok=True)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    db_file = data_dir / "test.db"
    return Config(
        telegram_bot_token="123456:TEST_TOKEN",
        allowed_user_id="999999",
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


def test_encryption_at_rest(tmp_path):
    key1 = Fernet.generate_key().decode("utf-8")
    key2 = Fernet.generate_key().decode("utf-8")
    c1 = SecretCipher(key1, tmp_path / "k1")
    c2 = SecretCipher(key2, tmp_path / "k2")

    enc = c1.encrypt("ABCD-1234-EFGH-5678")
    assert enc is not None and "ABCD" not in enc
    assert c1.decrypt(enc) == "ABCD-1234-EFGH-5678"
    assert c2.decrypt(enc) is None


def test_five_accounts_priority_exhaustion_alert_and_auto_pause(tmp_path):
    async def _run():
        cfg = _make_test_config(tmp_path)
        rt = RuntimeServices(cfg)
        notifier = FakeNotifier()
        rt.notifier = notifier
        await rt.db.init()

        try:
            # Accounts 1-4 have low balance (50), Account 5 (Reserve) has 500
            await _setup_funded_accounts(rt, {1: 50.0, 2: 50.0, 3: 50.0, 4: 50.0, 5: 500.0})

            # Order needing ₹100 should alert about Accounts 1-4 exhaustion and allocate Account #5
            acc, code = await rt.account_manager.allocate_account_for_order(
                order_id="ORD_TEST_1",
                required_amount=100.0,
                alert_callback=notifier.send_alert,
            )
            assert code == "OK"
            assert acc is not None and acc.id == 5
            assert any("Accounts 1–4 Exhausted" in a for a in notifier.alerts)

            # Release Account 5 with ₹100 spent (₹400 left)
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

            # Order needing ₹1000 exceeds even Account 5 -> must AUTO-PAUSE & alert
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

        used_sessions: list[str] = []

        async def fake_purchase(**kwargs):
            used_sessions.append(Path(kwargs["storage_path"]).name)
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

                    # Wait for background workers to complete all 5 orders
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

                    # Verify DB stores encrypted code (not plaintext)
                    async with rt.db.session_factory() as session:
                        db_row = await session.get(Order, final_order["order_id"])
                        assert db_row.encrypted_code is not None
                        assert final_order["code"] not in db_row.encrypted_code

                    # Verify Telegram card was edited in-place with Code, Delivery Time & Received!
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


def test_manual_review_on_ambiguous_topup_and_admin_resolve(tmp_path):
    async def _run():
        cfg = _make_test_config(tmp_path, dry_run=False)
        rt = RuntimeServices(cfg)
        notifier = FakeNotifier()
        rt.notifier = notifier
        rt.order_engine.notifier = notifier
        await rt.db.init()
        await rt.catalog_sync.seed_from_json()
        await _setup_funded_accounts(rt, {1: 1000.0})

        async def fake_ambiguous_topup(**kwargs):
            return {
                "success": False,
                "status": "MANUAL_REVIEW",
                "needs_manual_review": True,
                "delivery_type": "DIRECT_TOPUP",
                "code": None,
                "pin": None,
                "payable_price": 67.5,
                "provider_order_id": "RTR_TOPUP_55",
                "duration_seconds": 12.5,
                "error_code": "MANUAL_REVIEW_REQUIRED",
                "error": "Direct top-up confirmation unverified; held for manual review.",
            }

        rt.order_engine.start_workers()
        try:
            with patch(
                "monitor_bot.core.order_engine.purchase_product",
                side_effect=fake_ambiguous_topup,
            ):
                order_dict, created = await rt.order_engine.create_order(
                    external_order_id="EX_BGMI_1",
                    idempotency_key="IDEM_BGMI_1",
                    product_keyword="bgmi-uc-purchase",
                    requested_value="67.5",
                    is_custom=False,
                    gaming_uid="5566778899",
                )
                assert created is True

                for _ in range(30):
                    cur = await rt.order_engine.get_order("EX_BGMI_1")
                    if cur["status"] == "MANUAL_REVIEW":
                        break
                    await asyncio.sleep(0.1)

                cur = await rt.order_engine.get_order("EX_BGMI_1")
                assert cur["status"] == "MANUAL_REVIEW"
                assert cur["provider_order_id"] == "RTR_TOPUP_55"

                # Admin verifies on Rooter and resolves manually
                resolved = await rt.order_engine.resolve_manual_review(
                    order_ref="EX_BGMI_1",
                    new_status="COMPLETED",
                    note="Verified UC credited on Rooter",
                )
                assert resolved["status"] == "COMPLETED"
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

def test_unit_price_stripping_and_oos_status():
    from monitor_bot.core.catalog_sync import compute_product_stock_status
    from monitor_bot.rooter_client import make_option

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

    assert compute_product_stock_status(0, 5, allow_custom=False) == "OUT_OF_STOCK"
    assert compute_product_stock_status(3, 2, allow_custom=False) == "PARTIAL"
    assert compute_product_stock_status(4, 0, allow_custom=False) == "IN_STOCK"

