import asyncio
import inspect
import logging
import time
from datetime import timedelta
from pathlib import Path
from typing import Optional, Callable, Awaitable, Any

from sqlalchemy import select

from monitor_bot.config import Config
from monitor_bot.core.database import (
    Account,
    AccountTransaction,
    AppSetting,
    Database,
    utcnow,
)
from monitor_bot.core.security import SecretCipher
from monitor_bot.rooter_client import check_account_session, import_cookie_detailed

logger = logging.getLogger(__name__)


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


class AccountManager:
    """
    Production 5-Account Pool Manager (V3):
    - Priority-based atomic allocation (1 active purchase per account, max 5 parallel)
    - Per-account cooldown & circuit breaker on consecutive transient failures
    - Encrypted session storage (disk + Fernet DB backup)
    - Live post-order closing wallet balance sync (wallet_after)
    - Exact ledger refund when admin resolves MANUAL_REVIEW -> FAILED
    - Urgent alert when Accounts 1-4 are exhausted (before Reserve Account #5 is used)
    - Auto-pause when Reserve Account #5 is also insufficient/unavailable
    """

    def __init__(self, db: Database, cipher: SecretCipher, config: Config):
        self.db = db
        self.cipher = cipher
        self.config = config
        self._alloc_lock = asyncio.Lock()
        self._last_reserve_alert_ts: float = -9999.0
        self._last_pause_alert_ts: float = -9999.0

    async def restore_sessions_from_db(self):
        """Restores encrypted sessions from DB to disk on container startup/redeploy."""
        async with self.db.session_factory() as session:
            accounts = (
                await session.execute(select(Account).order_by(Account.id))
            ).scalars().all()
            restored = 0
            for acc in accounts:
                path = Path(acc.session_path)
                if not path.is_file() and acc.encrypted_session:
                    raw_json = self.cipher.decrypt(acc.encrypted_session)
                    if raw_json:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(raw_json, encoding="utf-8")
                        restored += 1
            if restored:
                logger.info("Restored %d encrypted account session(s) from database", restored)

    async def backup_session_to_db(
        self,
        account_id: int,
        wallet_balance: Optional[float] = None,
        is_healthy: bool = True,
        health_note: str = "Session active",
    ) -> Optional[Account]:
        """Encrypts disk storage_state JSON into DB and updates health/balance."""
        async with self.db.session_factory() as session:
            acc = await session.get(Account, account_id)
            if not acc:
                return None

            path = Path(acc.session_path)
            if path.is_file():
                raw_json = path.read_text(encoding="utf-8")
                acc.encrypted_session = self.cipher.encrypt(raw_json)

            acc.is_healthy = is_healthy
            acc.health_note = health_note[:250]
            acc.last_health_check_at = utcnow()
            if is_healthy:
                acc.consecutive_failures = 0
                acc.cooldown_until = None
            if wallet_balance is not None:
                acc.balance = round(float(wallet_balance), 2)

            await session.commit()
            return acc

    async def import_cookie_for_account(self, account_id: int, raw_input: str) -> dict:
        """Website Admin Panel cookie/token import with live verification & encrypted DB backup."""
        acc = await self.get_account(account_id)
        if not acc:
            return {"ok": False, "error": f"Account #{account_id} not found"}

        res = await import_cookie_detailed(raw_input, None, acc.session_path)
        ok = bool(res.get("ok"))
        bal = res.get("wallet_balance")
        logged_in = bool(res.get("logged_in"))
        msg = str(res.get("message", ""))

        if ok:
            await self.backup_session_to_db(
                account_id=account_id,
                wallet_balance=bal,
                is_healthy=logged_in,
                health_note="Imported via Admin Cookie/Token" if logged_in else msg[:200],
            )
        return {
            "ok": ok,
            "account_id": account_id,
            "logged_in": logged_in,
            "wallet_balance": bal,
            "message": msg,
        }

    async def get_account(self, account_id: int) -> Optional[Account]:
        async with self.db.session_factory() as session:
            return await session.get(Account, account_id)

    async def get_session_path(self, account_id: int) -> str:
        acc = await self.get_account(account_id)
        if not acc:
            raise ValueError(
                f"Account #{account_id} does not exist (valid: 1-{self.config.max_accounts})"
            )
        return acc.session_path

    async def clear_account_session(self, account_id: int) -> bool:
        async with self.db.session_factory() as session:
            acc = await session.get(Account, account_id)
            if not acc:
                return False

            path = Path(acc.session_path)
            if path.is_file():
                try:
                    path.unlink()
                except Exception:
                    pass

            acc.encrypted_session = None
            acc.is_healthy = False
            acc.is_busy = False
            acc.active_order_id = None
            acc.consecutive_failures = 0
            acc.cooldown_until = None
            acc.health_note = "Logged out manually"
            acc.last_health_check_at = utcnow()
            await session.commit()
            return True

    async def set_account_balance(
        self,
        account_id: int,
        new_balance: float,
        note: str = "Manual admin update",
    ) -> Optional[Account]:
        async with self.db.session_factory() as session:
            acc = await session.get(Account, account_id)
            if not acc:
                return None
            clean_bal = round(max(0.0, float(new_balance)), 2)
            diff = round(clean_bal - (acc.balance or 0.0), 2)
            acc.balance = clean_bal
            session.add(
                AccountTransaction(
                    account_id=acc.id,
                    tx_type="BALANCE_SYNC",
                    amount=diff,
                    balance_after=clean_bal,
                    note=note[:250],
                )
            )
            await session.commit()
            return acc

    async def set_account_active(self, account_id: int, is_active: bool) -> Optional[Account]:
        async with self.db.session_factory() as session:
            acc = await session.get(Account, account_id)
            if not acc:
                return None
            acc.is_active = is_active
            if is_active:
                acc.consecutive_failures = 0
                acc.cooldown_until = None
            await session.commit()
            return acc

    async def refresh_account_health(self, account_id: int) -> dict:
        acc = await self.get_account(account_id)
        if not acc:
            return {"ok": False, "error": f"Account #{account_id} not found"}

        result = await check_account_session(acc.session_path)
        async with self.db.session_factory() as session:
            row = await session.get(Account, account_id)
            row.is_healthy = bool(result.get("healthy"))
            row.health_note = str(result.get("reason", ""))[:250]
            row.last_health_check_at = utcnow()
            if row.is_healthy:
                row.consecutive_failures = 0
                row.cooldown_until = None
            if result.get("wallet_balance") is not None:
                row.balance = round(float(result["wallet_balance"]), 2)
            await session.commit()

            return {
                "ok": True,
                "account_id": row.id,
                "healthy": row.is_healthy,
                "balance": row.balance,
                "available_balance": row.available_balance,
                "reason": row.health_note,
            }

    async def is_purchases_paused(self) -> tuple[bool, str]:
        async with self.db.session_factory() as session:
            paused_row = await session.get(AppSetting, "purchases_paused")
            reason_row = await session.get(AppSetting, "purchases_paused_reason")
            paused = bool(paused_row and paused_row.value.lower() == "true")
            reason = reason_row.value if reason_row else ""
            return paused, reason

    async def set_purchases_paused(self, paused: bool, reason: str = ""):
        async with self.db.session_factory() as session:
            p_row = await session.get(AppSetting, "purchases_paused")
            r_row = await session.get(AppSetting, "purchases_paused_reason")
            val = "true" if paused else "false"
            if p_row:
                p_row.value = val
            else:
                session.add(AppSetting(key="purchases_paused", value=val))
            if r_row:
                r_row.value = reason
            else:
                session.add(AppSetting(key="purchases_paused_reason", value=reason))
            await session.commit()

    async def reset_stale_busy_flags(self) -> list[tuple[int, Optional[str]]]:
        """Called on server startup during crash recovery."""
        cleared: list[tuple[int, Optional[str]]] = []
        async with self.db.session_factory() as session:
            rows = (
                await session.execute(select(Account).where(Account.is_busy == True))  # noqa: E712
            ).scalars().all()
            for acc in rows:
                cleared.append((acc.id, acc.active_order_id))
                acc.is_busy = False
                acc.active_order_id = None
                acc.reserved_balance = 0.0
            await session.commit()
        return cleared

    async def allocate_account_for_order(
        self,
        order_id: str,
        required_amount: float,
        alert_callback: Optional[Callable[..., Awaitable[Any]]] = None,
    ) -> tuple[Optional[Account], str]:
        """
        Atomically selects the best eligible account & reserves balance.
        Returns (Account, "OK") or (None, reason_code):
          - "PURCHASES_PAUSED:<reason>"
          - "ALL_ACCOUNTS_BUSY" (caller keeps order queued & retries shortly)
          - "ALL_ACCOUNTS_EXHAUSTED_PAUSED" (Account 5 also insufficient -> auto-paused)
        """
        amount = round(max(0.0, float(required_amount)), 2)

        async with self._alloc_lock:
            paused, paused_reason = await self.is_purchases_paused()
            if paused:
                return None, f"PURCHASES_PAUSED:{paused_reason}"

            async with self.db.session_factory() as session:
                accounts = (
                    await session.execute(
                        select(Account).order_by(Account.priority.asc(), Account.id.asc())
                    )
                ).scalars().all()

                reserve_id = self.config.max_accounts if self.config.max_accounts >= 5 else None
                primary_accounts = [a for a in accounts if a.id != reserve_id]
                reserve_account = next((a for a in accounts if a.id == reserve_id), None)

                def _is_funded_and_healthy(a: Account) -> bool:
                    return (
                        a.is_active
                        and a.is_healthy
                        and not a.is_in_cooldown
                        and Path(a.session_path).is_file()
                        and a.available_balance >= amount
                    )

                # 1. Try idle primary accounts (1..4) in priority order
                for acc in primary_accounts:
                    if not acc.is_busy and _is_funded_and_healthy(acc):
                        acc.is_busy = True
                        acc.active_order_id = order_id
                        acc.reserved_balance = round(acc.reserved_balance + amount, 2)
                        await session.commit()
                        return acc, "OK"

                # Check if any primary account is merely busy (has enough balance once free)
                primary_capable_but_busy = any(
                    a.is_active
                    and a.is_healthy
                    and not a.is_in_cooldown
                    and a.is_busy
                    and Path(a.session_path).is_file()
                    and a.available_balance >= amount
                    for a in primary_accounts
                )

                # 2. Primary accounts 1-4 exhausted for this amount -> check Account 5 (Reserve)
                if reserve_account is not None:
                    now = time.monotonic()
                    if not primary_capable_but_busy and alert_callback and (now - self._last_reserve_alert_ts) > 120:
                        self._last_reserve_alert_ts = now
                        summary_lines = [
                            f"• Acc #{a.id}: ₹{a.available_balance:.2f} ({'Healthy' if a.is_healthy else 'Unhealthy'})"
                            for a in primary_accounts
                        ]
                        await _dispatch_alert(
                            alert_callback,
                            "🚨 **URGENT: Accounts 1–4 Exhausted!**\n"
                            f"Order `{order_id}` needs `₹{amount:.2f}`.\n"
                            + "\n".join(summary_lines)
                            + f"\n\n⚡ Switching to **Reserve Account #{reserve_account.id}** "
                            f"(Avail: ₹{reserve_account.available_balance:.2f}). Please top up Accounts 1–4!",
                            alert_type="RESERVE_ACCOUNT_ACTIVE",
                            severity="WARNING",
                            title="Accounts 1–4 Exhausted — Using Reserve #5",
                            order_id=order_id,
                        )

                    if not reserve_account.is_busy and _is_funded_and_healthy(reserve_account):
                        reserve_account.is_busy = True
                        reserve_account.active_order_id = order_id
                        reserve_account.reserved_balance = round(
                            reserve_account.reserved_balance + amount, 2
                        )
                        await session.commit()
                        return reserve_account, "OK"

                    if (
                        reserve_account.is_active
                        and reserve_account.is_healthy
                        and not reserve_account.is_in_cooldown
                        and reserve_account.is_busy
                        and reserve_account.available_balance >= amount
                    ):
                        return None, "ALL_ACCOUNTS_BUSY"

                if primary_capable_but_busy:
                    return None, "ALL_ACCOUNTS_BUSY"

            # 3. No account (including Reserve Account #5) can fulfill -> Auto-Pause + Critical Alert
            reason = (
                f"Insufficient balance or unhealthy sessions across all accounts for ₹{amount:.2f}"
            )
            await self.set_purchases_paused(True, reason=reason)
            now = time.monotonic()
            if alert_callback and (now - self._last_pause_alert_ts) > 60:
                self._last_pause_alert_ts = now
                await _dispatch_alert(
                    alert_callback,
                    "🛑 **CRITICAL: ALL 5 ACCOUNTS EXHAUSTED — PURCHASES AUTO-PAUSED!**\n\n"
                    f"Order `{order_id}` needed `₹{amount:.2f}`, lekin Reserve Account #5 mein bhi "
                    "sufficient balance ya healthy session nahi hai.\n\n"
                    "👉 Top up wallet / refresh sessions, phir Admin Panel se Resume (ya `/resume`) chalao.",
                    alert_type="ACCOUNTS_EXHAUSTED",
                    severity="CRITICAL",
                    title="ALL 5 ACCOUNTS EXHAUSTED — Queue Auto-Paused",
                    order_id=order_id,
                )
            return None, "ALL_ACCOUNTS_EXHAUSTED_PAUSED"

    async def finalize_account_order(
        self,
        account_id: int,
        order_id: str,
        reserved_amount: float,
        actual_spent: Optional[float],
        outcome: str,
        mark_unhealthy_reason: Optional[str] = None,
        wallet_after: Optional[float] = None,
        transient_failure: bool = False,
    ):
        """
        Releases lock & reserved balance after purchase finishes.
        Supports live closing wallet_after sync and circuit-breaker cooldowns.
        outcome: COMPLETED | FAILED | CANCELLED | MANUAL_REVIEW
        """
        async with self._alloc_lock:
            async with self.db.session_factory() as session:
                acc = await session.get(Account, account_id)
                if not acc:
                    return

                res_amt = round(max(0.0, float(reserved_amount)), 2)
                acc.reserved_balance = round(max(0.0, (acc.reserved_balance or 0.0) - res_amt), 2)
                if acc.active_order_id == order_id:
                    acc.is_busy = False
                    acc.active_order_id = None

                if mark_unhealthy_reason:
                    acc.is_healthy = False
                    acc.health_note = mark_unhealthy_reason[:250]
                    acc.last_health_check_at = utcnow()
                elif outcome == "COMPLETED":
                    acc.consecutive_failures = 0
                    acc.cooldown_until = None
                elif transient_failure:
                    acc.consecutive_failures = (acc.consecutive_failures or 0) + 1
                    acc.cooldown_until = utcnow() + timedelta(
                        seconds=self.config.account_cooldown_seconds
                    )
                    if acc.consecutive_failures >= self.config.account_max_consecutive_failures:
                        acc.is_healthy = False
                        acc.health_note = (
                            f"Circuit-breaker tripped after {acc.consecutive_failures} consecutive failures"
                        )
                        acc.last_health_check_at = utcnow()

                if outcome == "COMPLETED":
                    spent = round(
                        max(0.0, float(actual_spent if actual_spent is not None else res_amt)), 2
                    )
                    if wallet_after is not None and wallet_after >= 0:
                        acc.balance = round(float(wallet_after), 2)
                    else:
                        acc.balance = round(max(0.0, (acc.balance or 0.0) - spent), 2)
                    session.add(
                        AccountTransaction(
                            account_id=acc.id,
                            order_id=order_id,
                            tx_type="PURCHASE_DEBIT",
                            amount=-spent,
                            balance_after=acc.balance,
                            note=f"Completed order {order_id}",
                        )
                    )
                elif outcome == "MANUAL_REVIEW":
                    spent = round(
                        max(0.0, float(actual_spent if actual_spent is not None else res_amt)), 2
                    )
                    if wallet_after is not None and wallet_after >= 0:
                        acc.balance = round(float(wallet_after), 2)
                    else:
                        acc.balance = round(max(0.0, (acc.balance or 0.0) - spent), 2)
                    session.add(
                        AccountTransaction(
                            account_id=acc.id,
                            order_id=order_id,
                            tx_type="MANUAL_REVIEW_HOLD",
                            amount=-spent,
                            balance_after=acc.balance,
                            note=f"Held pending manual review for {order_id}",
                        )
                    )

                await session.commit()

    async def refund_manual_review_hold(
        self,
        account_id: int,
        order_id: str,
        refund_amount: float,
        note: str = "Admin marked MANUAL_REVIEW as FAILED",
    ):
        """Restores held account balance when admin verifies Rooter did not charge a MANUAL_REVIEW order."""
        async with self._alloc_lock:
            async with self.db.session_factory() as session:
                acc = await session.get(Account, account_id)
                if not acc:
                    return
                amt = round(max(0.0, float(refund_amount)), 2)
                if amt <= 0:
                    return
                acc.balance = round((acc.balance or 0.0) + amt, 2)
                session.add(
                    AccountTransaction(
                        account_id=acc.id,
                        order_id=order_id,
                        tx_type="MANUAL_REVIEW_REFUND",
                        amount=amt,
                        balance_after=acc.balance,
                        note=note[:250],
                    )
                )
                await session.commit()

    async def list_accounts_summary(self) -> list[dict]:
        async with self.db.session_factory() as session:
            accounts = (
                await session.execute(
                    select(Account).order_by(Account.priority.asc(), Account.id.asc())
                )
            ).scalars().all()
            return [
                {
                    "id": a.id,
                    "name": a.name,
                    "priority": a.priority,
                    "is_active": a.is_active,
                    "is_healthy": a.is_healthy,
                    "is_busy": a.is_busy,
                    "is_in_cooldown": a.is_in_cooldown,
                    "consecutive_failures": a.consecutive_failures,
                    "active_order_id": a.active_order_id,
                    "balance": round(a.balance or 0.0, 2),
                    "reserved_balance": round(a.reserved_balance or 0.0, 2),
                    "available_balance": a.available_balance,
                    "has_session_file": Path(a.session_path).is_file(),
                    "health_note": a.health_note or "",
                    "last_health_check_at": (
                        a.last_health_check_at.isoformat() if a.last_health_check_at else None
                    ),
                }
                for a in accounts
            ]
