import asyncio
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import func, select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from monitor_bot.core.database import AppSetting, CatalogProduct, Order
from monitor_bot.core.pricing import (
    calculate_customer_price,
    get_global_margin,
    set_global_margin,
    set_product_margin,
)
from monitor_bot.core.runtime import RuntimeServices, get_runtime
from monitor_bot.rooter_client import (
    fetch_live_denominations,
    handle_cookie_import,
    inspect_product,
    inspect_rooter,
    perform_login,
    purchase_product,
    take_manual_screenshot,
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

CATALOG_PATH = Path(__file__).resolve().parent.parent / "catalog" / "giftcards.json"


def load_catalog():
    with CATALOG_PATH.open("r", encoding="utf-8") as file:
        data = json.load(file)
    if not isinstance(data, dict):
        raise ValueError("Catalog must be a JSON object")
    return data


def _get_runtime(context: ContextTypes.DEFAULT_TYPE) -> RuntimeServices:
    return context.application.bot_data["runtime"]


def _parse_account_arg(args: list[str], max_accounts: int, default_acc: int = 1) -> tuple[int, list[str]]:
    if args and args[0].isdigit():
        num = int(args[0])
        if 1 <= num <= max_accounts:
            return num, args[1:]
    return default_acc, args


async def _get_low_balance_threshold(rt: RuntimeServices) -> float:
    async with rt.db.session_factory() as session:
        row = await session.get(AppSetting, "low_balance_threshold")
        if row:
            try:
                return float(row.value)
            except ValueError:
                pass
    return 500.0


async def _pick_manual_storage_path(rt: RuntimeServices, preferred_acc_id: Optional[int] = None) -> tuple[int, str]:
    if preferred_acc_id:
        return preferred_acc_id, await rt.account_manager.get_session_path(preferred_acc_id)

    accounts = await rt.account_manager.list_accounts_summary()
    for acc in accounts:
        if acc["is_active"] and acc["is_healthy"] and acc["has_session_file"]:
            return acc["id"], await rt.account_manager.get_session_path(acc["id"])
    for acc in accounts:
        if acc["has_session_file"]:
            return acc["id"], await rt.account_manager.get_session_path(acc["id"])
    return 1, await rt.account_manager.get_session_path(1)


def button(text, callback_data):
    return InlineKeyboardButton(text, callback_data=callback_data)


def category_keyboard(catalog):
    return InlineKeyboardMarkup([
        [button(f"🎁 {name}", f"cat:{index}")]
        for index, name in enumerate(catalog.keys())
    ])


def app_keyboard(apps, status_by_keyword: Optional[dict[str, str]] = None):
    status_map = status_by_keyword or {}
    rows = []
    for index, (name, info) in enumerate(apps.items()):
        kw = (
            info.get("keyword", name.lower().replace(" ", "-"))
            if isinstance(info, dict)
            else name.lower().replace(" ", "-")
        ).strip().lower()
        st = status_map.get(kw)
        if st == "OUT_OF_STOCK":
            label = f"🔴 {name} (OUT OF STOCK)"
        elif st == "PARTIAL":
            label = f"🟡 {name} (Partial Stock)"
        elif st == "IN_STOCK":
            label = f"🟢 {name}"
        else:
            label = name
        rows.append([button(label, f"app:{index}")])
    rows.append([button("⬅️ Back to categories", "back:categories")])
    return InlineKeyboardMarkup(rows)


def value_keyboard(options, allow_custom=False):
    rows = []
    for index, opt in enumerate(options):
        if isinstance(opt, dict):
            display = opt.get("display", f"₹{opt.get('value')}")
            rows.append([button(display, f"val:{index}")])
        else:
            rows.append([button(f"₹{opt}", f"val:{index}")])

    if allow_custom:
        rows.append([button("✍️ Enter Custom Amount", "val:custom")])

    rows.append([button("⬅️ Back to apps", "back:apps")])
    return InlineKeyboardMarkup(rows)


def confirmation_keyboard(dry_run: bool = False):
    label = "✅ Confirm Purchase (DRY RUN)" if dry_run else "✅ Confirm Purchase (LIVE)"
    return InlineKeyboardMarkup([
        [button(label, "confirm:buy")],
        [button("⬅️ Back to values", "back:values")],
        [button("❌ Cancel", "cancel")],
    ])


def admin_panel_keyboard(paused: bool = False):
    toggle_btn = (
        button("▶️ Resume Queue", "panel:resume")
        if paused
        else button("⏸️ Pause Queue", "panel:pause")
    )
    return InlineKeyboardMarkup([
        [button("🏦 5 Accounts", "panel:accounts"), button("📦 Stock & OOS", "panel:stock")],
        [button("🔴 Only Out-of-Stock", "panel:oos"), button("📊 Profit & Stats", "panel:stats")],
        [button("🧾 Recent Orders", "panel:orders"), button("💹 Margin Info", "panel:margin")],
        [button("🔄 Sync Prices Now", "panel:sync"), toggle_btn],
        [button("🩺 Heal All Accounts", "panel:heal"), button("🛍️ Manual Buy", "panel:buy")],
    ])


async def authorized(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rt = _get_runtime(context)
    user = update.effective_user
    chat = update.effective_chat
    allowed_users = rt.config.allowed_user_ids

    if (
        user is None
        or chat is None
        or user.id not in allowed_users
        or chat.type != "private"
    ):
        if update.callback_query:
            await update.callback_query.answer("Access denied.", show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text("Access denied.")
        return False
    return True


async def show_categories(message, context):
    catalog = load_catalog()
    active_acc = context.user_data.get("active_account_id")
    context.user_data.clear()
    if active_acc:
        context.user_data["active_account_id"] = active_acc
    context.user_data["screen"] = "categories"
    await message.reply_text(
        "🎁 Rooter Gift Card Bot\n\nChoose a category:",
        reply_markup=category_keyboard(catalog),
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    paused, _ = await rt.account_manager.is_purchases_paused()
    await update.effective_message.reply_text(
        "🤖 *Rooter Gift Card Fulfillment Admin Panel (V2)*\n\n"
        "Neeche buttons se direct control karo ya `/help` dekh lo:",
        reply_markup=admin_panel_keyboard(paused=paused),
        parse_mode="Markdown",
    )


async def panel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    paused, pause_reason = await rt.account_manager.is_purchases_paused()
    accounts = await rt.account_manager.list_accounts_summary()
    healthy = sum(1 for a in accounts if a["is_active"] and a["is_healthy"])
    total_avail = sum(a["available_balance"] for a in accounts)
    stock = await rt.catalog_sync.get_stock_report()
    async with rt.db.session_factory() as session:
        g_margin = await get_global_margin(session)

    mode = "DRY RUN" if rt.config.dry_run else "LIVE"
    text = (
        "🎛️ *Admin Control Center*\n\n"
        f"• **Mode:** `{mode}` | **Queue:** `{'PAUSED' if paused else 'ACTIVE'}`\n"
        f"• **Accounts:** `{healthy}/{len(accounts)}` healthy | **Pool:** `₹{total_avail:.2f}`\n"
        f"• **Global Margin:** `{g_margin}%`\n"
        f"• **Catalog Stock:** 🟢 `{len(stock['in_stock'])}` | 🟡 `{len(stock['partial'])}` | 🔴 `{len(stock['out_of_stock'])}` OOS"
    )
    if paused and pause_reason:
        text += f"\n• **Pause Reason:** _{pause_reason}_"

    await update.effective_message.reply_text(
        text,
        reply_markup=admin_panel_keyboard(paused=paused),
        parse_mode="Markdown",
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return

    help_text = (
        "🤖 *Rooter Fulfillment Admin Panel (V2)*\n\n"
        "🎛️ *Quick Control & Reports:*\n"
        "• `/panel` ya `/dashboard` — One-tap Admin Control Panel\n"
        "• `/stats` — Today & All-Time Profit, Sales & Delivery Time\n"
        "• `/stock` — All products In-Stock / Partial / Out-of-Stock report\n"
        "• `/oos` — Sirf Out-of-Stock products & packs ki list\n"
        "• `/lowbalance <amount>` — Low balance warning limit set (default ₹500)\n\n"
        "🔐 *Account Auth (1–5 Accounts):*\n"
        "• `/login <mobile>` ya `/login 2 <mobile>` — Mobile OTP login\n"
        "• `/otp <code>` — Pending login ka OTP\n"
        "• `/cookie <token>` ya `/cookie 2 <token>` — Token/JSON import\n"
        "• `.json` file upload (caption mein `1-5` account number likho)\n"
        "• `/logout [acc_id]` — Session clear\n"
        "• `/accounts` — All 5 accounts balance, health & busy status\n"
        "• `/balance <acc_id> <amount>` — Balance update\n"
        "• `/heal [acc_id]` ya `/refresh [acc_id]` — Live health & balance check\n\n"
        "💹 *Pricing & Catalog Sync:*\n"
        "• `/margin` — Current global & product margins\n"
        "• `/margin <percent>` — Global margin set (e.g. `/margin 1.5`)\n"
        "• `/margin <keyword> <percent|reset>` — Product-wise margin\n"
        "• `/sync [keyword]` — Rooter live prices & stock sync\n\n"
        "📦 *Orders & Safety:*\n"
        "• `/orders [status]` — Recent orders\n"
        "• `/order <order_id>` — Order full detail\n"
        "• `/testorder <keyword> <amount> [uid]` — Pipeline order test\n"
        "• `/resolve <order_id> COMPLETED [code] [pin]` — Manual review approve\n"
        "• `/resolve <order_id> FAILED [note]` — Manual review fail mark\n"
        "• `/pause [reason]` / `/resume` — Fulfillment queue pause/resume\n\n"
        "🛍️ *Manual Buy & Debug:*\n"
        "• `/buy` — Interactive manual purchase\n"
        "• `/screenshot [acc_id]` ya `/screen [acc_id]` — Live screenshot\n"
        "• `/status` / `/inspect` / `/product <url>` / `/cancel`"
    )
    await update.effective_message.reply_text(help_text, parse_mode="Markdown")


# =========================
# AUTH: LOGIN / OTP / COOKIE / LOGOUT
# =========================

async def login_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)

    if not context.args:
        await update.effective_message.reply_text(
            "Usage:\n"
            "`/login 9876543210` (Account #1)\n"
            "`/login 2 9876543210` (Account #2)",
            parse_mode="Markdown",
        )
        return

    acc_id, rest = _parse_account_arg(context.args, rt.config.max_accounts, default_acc=1)
    if not rest:
        await update.effective_message.reply_text(
            "❌ Mobile number missing. Example: `/login 1 9876543210`",
            parse_mode="Markdown",
        )
        return

    mobile = rest[0].strip()
    existing_otp = context.user_data.get("otp_future")
    if existing_otp and not existing_otp.done():
        await update.effective_message.reply_text(
            "⚠️ Ek login already OTP ke wait mein hai. Pehle `/otp <code>` bhejo ya `/cancel` karo.",
            parse_mode="Markdown",
        )
        return

    storage_path = await rt.account_manager.get_session_path(acc_id)
    otp_future: asyncio.Future = asyncio.get_running_loop().create_future()
    context.user_data["otp_future"] = otp_future
    context.user_data["otp_account_id"] = acc_id
    chat_id = update.effective_chat.id

    async def status_cb(text: str, photo_path: Optional[str] = None):
        prefixed = f"🏦 *[Account #{acc_id}]* {text}"
        try:
            if photo_path and os.path.exists(photo_path):
                with open(photo_path, "rb") as photo:
                    await context.bot.send_photo(
                        chat_id=chat_id, photo=photo, caption=prefixed[:1000], parse_mode="Markdown"
                    )
            else:
                await context.bot.send_message(
                    chat_id=chat_id, text=prefixed, parse_mode="Markdown"
                )
        except Exception:
            await context.bot.send_message(chat_id=chat_id, text=f"[Account #{acc_id}] {text}")

    async def _run_login():
        try:
            result = await perform_login(
                mobile_number=mobile,
                otp_future=otp_future,
                storage_path=storage_path,
                status_callback=status_cb,
            )
            if result.get("success"):
                await rt.account_manager.backup_session_to_db(
                    account_id=acc_id,
                    wallet_balance=result.get("wallet_balance"),
                    is_healthy=bool(result.get("logged_in", True)),
                    health_note="Logged in via OTP",
                )
        finally:
            if context.user_data.get("otp_future") is otp_future:
                context.user_data.pop("otp_future", None)
                context.user_data.pop("otp_account_id", None)

    asyncio.create_task(_run_login())


async def otp_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: `/otp 123456`", parse_mode="Markdown")
        return

    otp_future = context.user_data.get("otp_future")
    if not otp_future or otp_future.done():
        await update.effective_message.reply_text(
            "⚠️ Koi active login OTP ka wait nahi kar raha. Pehle `/login <acc> <mobile>` chalao.",
            parse_mode="Markdown",
        )
        return

    otp_code = context.args[0].strip()
    otp_future.set_result(otp_code)
    acc_id = context.user_data.get("otp_account_id", 1)
    await update.effective_message.reply_text(
        f"🔐 OTP `{otp_code}` Account #{acc_id} ke liye bhej diya gaya hai...",
        parse_mode="Markdown",
    )


async def cookie_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)

    if not context.args:
        await update.effective_message.reply_text(
            "Usage:\n"
            "`/cookie <token_or_json>` (Account #1)\n"
            "`/cookie 2 <token_or_json>` (Account #2)",
            parse_mode="Markdown",
        )
        return

    acc_id = 1
    args = list(context.args)
    if len(args) >= 2 and args[0].isdigit() and 1 <= int(args[0]) <= rt.config.max_accounts:
        acc_id = int(args[0])
        args = args[1:]

    raw_input = " ".join(args).strip()
    storage_path = await rt.account_manager.get_session_path(acc_id)
    status_msg = await update.effective_message.reply_text(
        f"🍪 Importing token/cookie for Account #{acc_id}..."
    )

    success, msg = await handle_cookie_import(raw_input, None, storage_path)
    if success:
        bal_match = re.search(r"Wallet Balance:\s*₹([0-9,]+(?:\.[0-9]+)?)", msg)
        bal = float(bal_match.group(1).replace(",", "")) if bal_match else None
        is_healthy = ("Wallet Balance" in msg) or ("Session Active" in msg)
        await rt.account_manager.backup_session_to_db(
            account_id=acc_id,
            wallet_balance=bal,
            is_healthy=is_healthy,
            health_note="Imported via /cookie" if is_healthy else "Cookie saved, verify login",
        )

    await status_msg.edit_text(f"🏦 *Account #{acc_id}*\n{msg}", parse_mode="Markdown")


async def handle_document_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)

    document = update.message.document
    if not document or not document.file_name.endswith(".json"):
        return

    caption = (update.message.caption or "").strip()
    acc_id = 1
    cap_match = re.search(r"\b([1-9])\b", caption)
    if cap_match:
        num = int(cap_match.group(1))
        if 1 <= num <= rt.config.max_accounts:
            acc_id = num

    status_msg = await update.message.reply_text(
        f"📥 Processing uploaded cookie JSON for Account #{acc_id}..."
    )
    storage_path = await rt.account_manager.get_session_path(acc_id)

    try:
        file = await context.bot.get_file(document.file_id)
        file_bytes = await file.download_as_bytearray()
        json_str = file_bytes.decode("utf-8")

        success, msg = await handle_cookie_import(json_str, None, storage_path)
        if success:
            bal_match = re.search(r"Wallet Balance:\s*₹([0-9,]+(?:\.[0-9]+)?)", msg)
            bal = float(bal_match.group(1).replace(",", "")) if bal_match else None
            is_healthy = ("Wallet Balance" in msg) or ("Session Active" in msg)
            await rt.account_manager.backup_session_to_db(
                account_id=acc_id,
                wallet_balance=bal,
                is_healthy=is_healthy,
                health_note="Imported via JSON upload" if is_healthy else "JSON saved, verify login",
            )
        await status_msg.edit_text(f"🏦 *Account #{acc_id}*\n{msg}", parse_mode="Markdown")
    except Exception as e:
        await status_msg.edit_text(f"❌ File import error: {str(e)[:200]}")


async def logout_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    acc_id, _ = _parse_account_arg(context.args or [], rt.config.max_accounts, default_acc=1)

    ok = await rt.account_manager.clear_account_session(acc_id)
    if ok:
        await update.effective_message.reply_text(
            f"🔓 **Account #{acc_id} logged out!** Session file & DB backup clear ho gaya hai.",
            parse_mode="Markdown",
        )
    else:
        await update.effective_message.reply_text(f"❌ Account #{acc_id} nahi mila.")


# =========================
# V2 ADMIN: ACCOUNTS / STOCK / STATS / MARGIN / SYNC / ORDERS
# =========================

async def _build_accounts_text(rt: RuntimeServices) -> str:
    accounts = await rt.account_manager.list_accounts_summary()
    paused, pause_reason = await rt.account_manager.is_purchases_paused()
    low_thresh = await _get_low_balance_threshold(rt)

    lines = [
        "🏦 *Rooter Accounts Dashboard (5-Account Pool)*",
        f"⚙️ Queue Status: `{'PAUSED' if paused else 'ACTIVE'}`"
        + (f" ({pause_reason})" if paused and pause_reason else ""),
        f"⚠️ Low Balance Alert Limit: `₹{low_thresh:.0f}`",
        "",
    ]
    total_avail = 0.0
    for a in accounts:
        total_avail += a["available_balance"]
        health_icon = "🟢" if a["is_healthy"] else "🔴"
        low_tag = (
            " ⚠️ *LOW BAL*"
            if a["is_healthy"] and a["available_balance"] < low_thresh
            else ""
        )
        busy_tag = f" | ⚙️ BUSY (`{a['active_order_id']}`)" if a["is_busy"] else " | 💤 Idle"
        lines.append(
            f"{health_icon} *{a['name']}*{busy_tag}{low_tag}\n"
            f"   Bal: `₹{a['balance']:.2f}` | Res: `₹{a['reserved_balance']:.2f}` | "
            f"Avail: `₹{a['available_balance']:.2f}`\n"
            f"   Note: _{a['health_note'] or 'N/A'}_"
        )
    lines.append(f"\n💰 *Total Available Pool:* `₹{total_avail:.2f}`")
    return "\n".join(lines)


async def accounts_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    text = await _build_accounts_text(rt)
    await update.effective_message.reply_text(text, parse_mode="Markdown")


async def lowbalance_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    if not context.args:
        cur = await _get_low_balance_threshold(rt)
        await update.effective_message.reply_text(
            f"⚠️ Current Low Balance Alert Limit: `₹{cur:.2f}`\n"
            "Change karne ke liye: `/lowbalance 1000`",
            parse_mode="Markdown",
        )
        return
    try:
        val = max(0.0, round(float(context.args[0]), 2))
    except ValueError:
        await update.effective_message.reply_text("❌ Valid numeric amount daalo (e.g. `/lowbalance 1000`).", parse_mode="Markdown")
        return

    async with rt.db.session_factory() as session:
        row = await session.get(AppSetting, "low_balance_threshold")
        if row:
            row.value = str(val)
        else:
            session.add(AppSetting(key="low_balance_threshold", value=str(val)))
        await session.commit()

    await update.effective_message.reply_text(
        f"✅ Low balance alert limit set to **`₹{val:.2f}`**!",
        parse_mode="Markdown",
    )


async def _build_stock_text(rt: RuntimeServices, oos_only: bool = False) -> str:
    report = await rt.catalog_sync.get_stock_report()
    oos = report["out_of_stock"]
    partial = report["partial"]
    in_stock = report["in_stock"]

    lines = ["🔴 *Out-of-Stock Products Report*" if oos_only else "📦 *Live Rooter Stock & OOS Report*"]
    lines.append(
        f"🟢 In Stock: `{len(in_stock)}` | 🟡 Partial: `{len(partial)}` | 🔴 Out of Stock: `{len(oos)}`\n"
    )

    if oos:
        lines.append("🔴 *COMPLETELY OUT OF STOCK:*")
        for item in oos:
            custom_tag = " _(Custom input box visible)_" if item["allow_custom"] else ""
            lines.append(f"• *{item['name']}* (`{item['keyword']}`){custom_tag}")
        lines.append("")
    else:
        lines.append("✅ Koi bhi product completely Out of Stock nahi hai!\n")

    if partial:
        lines.append("🟡 *PARTIALLY OUT OF STOCK (In-Stock + OOS packs):*")
        for item in partial:
            sample_oos = ", ".join(item["oos_packs"][:5])
            more = f" +{len(item['oos_packs']) - 5} more" if len(item["oos_packs"]) > 5 else ""
            lines.append(
                f"• *{item['name']}* (`{item['in_stock_count']}` in / `{item['oos_count']}` OOS)\n"
                f"  ↳ OOS: `{sample_oos}{more}`"
            )
        lines.append("")

    if not oos_only and in_stock:
        lines.append("🟢 *FULLY IN STOCK:*")
        for item in in_stock:
            lines.append(f"• {item['name']} (`{item['in_stock_count']}` packs)")

    return "\n".join(lines)[:3950]


async def stock_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    text = await _build_stock_text(rt, oos_only=False)
    await update.effective_message.reply_text(text, parse_mode="Markdown")


async def oos_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    text = await _build_stock_text(rt, oos_only=True)
    await update.effective_message.reply_text(text, parse_mode="Markdown")


async def _build_stats_text(rt: RuntimeServices) -> str:
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    async with rt.db.session_factory() as session:
        total_orders = (await session.execute(select(func.count(Order.id)))).scalar() or 0
        completed_orders = (
            await session.execute(select(func.count(Order.id)).where(Order.status == "COMPLETED"))
        ).scalar() or 0
        failed_orders = (
            await session.execute(select(func.count(Order.id)).where(Order.status == "FAILED"))
        ).scalar() or 0
        review_orders = (
            await session.execute(select(func.count(Order.id)).where(Order.status == "MANUAL_REVIEW"))
        ).scalar() or 0

        all_rev, all_cost, all_profit, avg_time = (
            await session.execute(
                select(
                    func.coalesce(func.sum(Order.customer_price), 0.0),
                    func.coalesce(func.sum(Order.rooter_payable_price), 0.0),
                    func.coalesce(func.sum(Order.net_profit), 0.0),
                    func.coalesce(func.avg(Order.duration_seconds), 0.0),
                ).where(Order.status == "COMPLETED")
            )
        ).one()

        today_count, today_rev, today_profit = (
            await session.execute(
                select(
                    func.count(Order.id),
                    func.coalesce(func.sum(Order.customer_price), 0.0),
                    func.coalesce(func.sum(Order.net_profit), 0.0),
                ).where(Order.status == "COMPLETED", Order.created_at >= today_start)
            )
        ).one()

    return (
        "📊 *Sales, Profit & Performance Stats*\n\n"
        "📅 *Today (UTC):*\n"
        f"• Completed Orders: `{today_count}`\n"
        f"• Revenue: `₹{float(today_rev):.2f}`\n"
        f"• Net Profit: `₹{float(today_profit):.2f}`\n\n"
        "📈 *All-Time Summary:*\n"
        f"• Total Orders: `{total_orders}` (✅ `{completed_orders}` | ❌ `{failed_orders}` | ⚠️ `{review_orders}` Review)\n"
        f"• Total Rooter Spend: `₹{float(all_cost):.2f}`\n"
        f"• Total Revenue: `₹{float(all_rev):.2f}`\n"
        f"• Total Net Profit: `₹{float(all_profit):.2f}`\n"
        f"• Avg Delivery Time: `{float(avg_time):.1f}s`"
    )


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    text = await _build_stats_text(rt)
    await update.effective_message.reply_text(text, parse_mode="Markdown")


async def balance_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    if len(context.args or []) < 2:
        await update.effective_message.reply_text(
            "Usage: `/balance <acc_id> <amount>`\nExample: `/balance 1 5000`",
            parse_mode="Markdown",
        )
        return
    try:
        acc_id = int(context.args[0])
        amount = float(context.args[1])
    except ValueError:
        await update.effective_message.reply_text("❌ Valid account number aur amount daalo.")
        return

    acc = await rt.account_manager.set_account_balance(acc_id, amount, note="Set via Telegram /balance")
    if not acc:
        await update.effective_message.reply_text(f"❌ Account #{acc_id} not found.")
        return
    await update.effective_message.reply_text(
        f"💰 **Account #{acc.id} Balance Updated!**\n"
        f"• Total: `₹{acc.balance:.2f}`\n"
        f"• Available: `₹{acc.available_balance:.2f}`",
        parse_mode="Markdown",
    )


async def heal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    args = context.args or []

    if args and args[0].isdigit():
        acc_ids = [int(args[0])]
    else:
        acc_ids = list(range(1, rt.config.max_accounts + 1))

    status_msg = await update.effective_message.reply_text(
        f"🩺 Checking live session health & balance for account(s): {', '.join(map(str, acc_ids))}..."
    )

    lines = ["🩺 *Account Health Check Results*", ""]
    for aid in acc_ids:
        res = await rt.account_manager.refresh_account_health(aid)
        if not res.get("ok"):
            lines.append(f"• Acc #{aid}: ❌ {res.get('error')}")
        else:
            icon = "🟢" if res["healthy"] else "🔴"
            lines.append(
                f"{icon} *Acc #{aid}*: Bal `₹{res['balance']:.2f}` | {res['reason']}"
            )
    await status_msg.edit_text("\n".join(lines), parse_mode="Markdown")


async def _build_margin_text(rt: RuntimeServices) -> str:
    async with rt.db.session_factory() as session:
        g_margin = await get_global_margin(session)
        overrides = (
            await session.execute(
                select(CatalogProduct)
                .where(CatalogProduct.margin_percent_override.is_not(None))
                .order_by(CatalogProduct.keyword.asc())
            )
        ).scalars().all()
    sample_cust, sample_profit = calculate_customer_price(100.0, g_margin)
    lines = [
        "💹 *Flexible Profit Margin Settings*",
        f"• **Global Margin:** `{g_margin}%`",
        f"• **Example (₹100 Rooter cost):** User pays `₹{sample_cust:.2f}` (Profit `₹{sample_profit:.2f}`)",
    ]
    if overrides:
        lines.append("\n🎯 *Product-Specific Overrides:*")
        for p in overrides:
            lines.append(f"• `{p.keyword}` → `{p.margin_percent_override}%`")
    else:
        lines.append("\n_(No product-specific overrides — all use Global Margin)_")

    lines.append(
        "\n*Commands:*\n"
        "• `/margin 1.5` — Global 1.5% set\n"
        "• `/margin 0` — Zero margin (exact Rooter price)\n"
        "• `/margin bgmi-uc-purchase 2.5` — Specific product\n"
        "• `/margin bgmi-uc-purchase reset` — Back to global"
    )
    return "\n".join(lines)


async def margin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    args = context.args or []

    if not args:
        await update.effective_message.reply_text(await _build_margin_text(rt), parse_mode="Markdown")
        return

    async with rt.db.session_factory() as session:
        if len(args) == 1:
            try:
                new_val = await set_global_margin(session, float(args[0]))
                sample_cust, sample_profit = calculate_customer_price(100.0, new_val)
                await update.effective_message.reply_text(
                    f"✅ **Global Margin Updated to `{new_val}%`!**\n"
                    f"Ab exchange/website API par live price `Actual Rooter Price + {new_val}%` jayega.\n"
                    f"_(Example: ₹100 → ₹{sample_cust:.2f}, Profit ₹{sample_profit:.2f})_",
                    parse_mode="Markdown",
                )
            except ValueError as e:
                await update.effective_message.reply_text(f"❌ {e}")
            return

        keyword = args[0].strip().lower()
        val_arg = args[1].strip().lower()
        try:
            target = None if val_arg in ("reset", "default", "clear", "none") else float(val_arg)
            prod = await set_product_margin(session, keyword, target)
            if not prod:
                await update.effective_message.reply_text(
                    f"❌ Product keyword `{keyword}` nahi mila. `/stock` ya `giftcards.json` keywords check karo.",
                    parse_mode="Markdown",
                )
                return
            if target is None:
                await update.effective_message.reply_text(
                    f"✅ `{prod.keyword}` ka override hata diya gaya hai. Ab ye Global Margin follow karega.",
                    parse_mode="Markdown",
                )
            else:
                await update.effective_message.reply_text(
                    f"✅ `{prod.keyword}` ka custom margin **`{prod.margin_percent_override}%`** set ho gaya!",
                    parse_mode="Markdown",
                )
        except ValueError as e:
            await update.effective_message.reply_text(f"❌ {e}")


async def sync_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    args = context.args or []

    if args:
        kw = args[0].strip().lower()
        msg = await update.effective_message.reply_text(f"🔄 Syncing live prices for `{kw}`...", parse_mode="Markdown")
        res = await rt.catalog_sync.sync_single_product(kw)
        if res.get("ok"):
            await msg.edit_text(
                f"✅ Synced `{kw}`!\n"
                f"• Status: `{res.get('stock_status')}`\n"
                f"• In-stock packs: `{res['in_stock_count']}` / `{res['total_packs']}`",
                parse_mode="Markdown",
            )
        else:
            await msg.edit_text(f"❌ Sync failed for `{kw}`: {res.get('error')}", parse_mode="Markdown")
        return

    msg = await update.effective_message.reply_text(
        "🔄 Full catalog & price sync background mein start ho raha hai..."
    )

    async def _run_sync():
        res = await rt.catalog_sync.sync_all_products(trigger="telegram_manual")
        if res.get("status") == "ALREADY_RUNNING":
            await msg.edit_text("⏳ Ek sync already chal raha hai.")
            return
        oos_list = res.get("oos_products", [])
        oos_note = (
            f"\n🔴 *Out of Stock ({len(oos_list)}):* {', '.join(oos_list[:8])}"
            if oos_list
            else "\n🟢 Sabhi products mein stock available hai!"
        )
        await msg.edit_text(
            f"✅ *Catalog Sync Finished (`{res.get('status')}`)*\n"
            f"• Synced: `{res.get('products_synced')}/{res.get('products_total')}`\n"
            f"• Failed: `{res.get('products_failed')}`{oos_note}",
            parse_mode="Markdown",
        )

    asyncio.create_task(_run_sync())


async def testorder_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Triggers a real OrderEngine order directly from Telegram to test the Exchange pipeline."""
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    args = context.args or []
    if len(args) < 2:
        await update.effective_message.reply_text(
            "Usage: `/testorder <keyword> <amount> [uid]`\n"
            "Example: `/testorder flipkart-gift-cards 10`\n"
            "Example: `/testorder bgmi-uc-purchase 75 5566778899`\n"
            f"_(Current mode: `{'DRY RUN' if rt.config.dry_run else 'LIVE'}`)_",
            parse_mode="Markdown",
        )
        return

    keyword = args[0].strip().lower()
    amount = args[1].strip()
    gaming_uid = args[2].strip() if len(args) >= 3 else None
    ext_id = f"TG_TEST_{uuid.uuid4().hex[:6].upper()}"

    try:
        order_dict, _ = await rt.order_engine.create_order(
            external_order_id=ext_id,
            idempotency_key=ext_id,
            product_keyword=keyword,
            requested_value=amount,
            is_custom=False,
            gaming_uid=gaming_uid,
            source="TELEGRAM_ADMIN",
        )
        await update.effective_message.reply_text(
            f"🚀 Pipeline test order queued: `{order_dict['external_order_id']}` "
            f"(Mode: `{'DRY RUN' if rt.config.dry_run else 'LIVE'}`). "
            "Live updating order card upar aayega!",
            parse_mode="Markdown",
        )
    except Exception as e:
        await update.effective_message.reply_text(f"❌ Test order rejected: `{e}`", parse_mode="Markdown")


async def orders_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    status_filter = context.args[0].upper() if context.args else None
    orders = await rt.order_engine.list_recent_orders(limit=10, status=status_filter)

    if not orders:
        await update.effective_message.reply_text("📭 Koi matching order nahi mila.")
        return

    lines = [f"📦 *Recent Orders*{f' ({status_filter})' if status_filter else ''}", ""]
    for o in orders:
        t_str = f"{o['duration_seconds']:.1f}s" if o.get("duration_seconds") is not None else "-"
        lines.append(
            f"• `{o['external_order_id']}` | *{o['status']}* | Acc `#{o.get('account_id') or '-'}`\n"
            f"  {o['product_name']} (`{o['pack_label'] or o['requested_value']}`) | "
            f"Paid ₹{o['customer_price']:.2f} | Profit ₹{o['net_profit']:.2f} | ⏱️ {t_str}"
        )
    await update.effective_message.reply_text("\n".join(lines)[:4000], parse_mode="Markdown")


async def order_detail_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    if not context.args:
        await update.effective_message.reply_text("Usage: `/order <order_id_or_external_id>`", parse_mode="Markdown")
        return

    data = await rt.order_engine.get_order(context.args[0], include_secrets=True, mark_exchange_received=False)
    if not data:
        await update.effective_message.reply_text("❌ Order nahi mila.")
        return

    lines = [
        "🧾 *Order Details*",
        f"• Internal ID: `{data['order_id']}`",
        f"• Exchange ID: `{data['external_order_id']}`",
        f"• Status: `{data['status']}` ({data.get('delivery_type') or '-'})",
        f"• Product: {data['product_name']} (`{data['pack_label'] or data['requested_value']}`)",
        f"• Account: `#{data.get('account_id') or '-'}`",
        f"• Cost: `₹{data['rooter_payable_price']:.2f}` | User Paid: `₹{data['customer_price']:.2f}` (+{data['margin_percent']}%)",
        f"• Net Profit: `₹{data['net_profit']:.2f}`",
        f"• Delivery Time: `{data['duration_seconds']}s`" if data.get("duration_seconds") is not None else "• Delivery Time: `-`",
    ]
    if data.get("gaming_uid"):
        lines.append(f"• UID: `{data['gaming_uid']}`")
    if data.get("code"):
        lines.append(f"• Code: `{data['code']}`")
    if data.get("pin"):
        lines.append(f"• PIN: `{data['pin']}`")
    if data.get("provider_order_id"):
        lines.append(f"• Rooter Order ID: `{data['provider_order_id']}`")
    if data.get("error_message"):
        lines.append(f"• Error: `{data['error_message']}`")

    await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")


async def resolve_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    args = context.args or []
    if len(args) < 2:
        await update.effective_message.reply_text(
            "Usage:\n"
            "`/resolve <order_id> COMPLETED [code] [pin]`\n"
            "`/resolve <order_id> FAILED [reason]`",
            parse_mode="Markdown",
        )
        return

    order_ref = args[0]
    new_status = args[1].upper()
    code = args[2] if (new_status == "COMPLETED" and len(args) >= 3) else None
    pin = args[3] if (new_status == "COMPLETED" and len(args) >= 4) else None
    note = " ".join(args[2:]) if (new_status == "FAILED" and len(args) >= 3) else "Resolved via Telegram Admin"

    try:
        updated = await rt.order_engine.resolve_manual_review(
            order_ref=order_ref,
            new_status=new_status,
            code=code,
            pin=pin,
            note=note,
        )
    except ValueError as e:
        await update.effective_message.reply_text(f"❌ {e}")
        return

    if not updated:
        await update.effective_message.reply_text("❌ Order nahi mila.")
        return
    await update.effective_message.reply_text(
        f"✅ Order `{updated['external_order_id']}` updated to **`{updated['status']}`**!",
        parse_mode="Markdown",
    )


async def pause_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    reason = " ".join(context.args).strip() if context.args else "Manual admin pause"
    await rt.account_manager.set_purchases_paused(True, reason=reason)
    await update.effective_message.reply_text(
        f"⏸️ **Fulfillment Paused!**\nReason: _{reason}_\nUse `/resume` to restart.",
        parse_mode="Markdown",
    )


async def resume_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    resumed = await rt.order_engine.resume_paused_orders()
    await update.effective_message.reply_text(
        f"▶️ **Fulfillment Resumed!**\nRe-queued paused orders: `{resumed}`",
        parse_mode="Markdown",
    )


async def panel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()
    rt = _get_runtime(context)
    action = query.data.split(":", 1)[1]

    if action == "accounts":
        await query.message.reply_text(await _build_accounts_text(rt), parse_mode="Markdown")
    elif action == "stock":
        await query.message.reply_text(await _build_stock_text(rt, oos_only=False), parse_mode="Markdown")
    elif action == "oos":
        await query.message.reply_text(await _build_stock_text(rt, oos_only=True), parse_mode="Markdown")
    elif action == "stats":
        await query.message.reply_text(await _build_stats_text(rt), parse_mode="Markdown")
    elif action == "margin":
        await query.message.reply_text(await _build_margin_text(rt), parse_mode="Markdown")
    elif action == "orders":
        orders = await rt.order_engine.list_recent_orders(limit=8)
        if not orders:
            await query.message.reply_text("📭 Abhi tak koi exchange order nahi aaya.")
        else:
            lines = ["📦 *Recent Orders*", ""]
            for o in orders:
                lines.append(
                    f"• `{o['external_order_id']}` | *{o['status']}* | {o['product_name']} | ₹{o['customer_price']:.2f}"
                )
            await query.message.reply_text("\n".join(lines), parse_mode="Markdown")
    elif action == "sync":
        msg = await query.message.reply_text("🔄 Full catalog & stock sync start ho raha hai...")

        async def _bg():
            res = await rt.catalog_sync.sync_all_products(trigger="telegram_panel")
            if res.get("status") == "ALREADY_RUNNING":
                await msg.edit_text("⏳ Sync already chal raha hai.")
                return
            oos_list = res.get("oos_products", [])
            oos_note = f"\n🔴 Out of Stock ({len(oos_list)}): {', '.join(oos_list[:8])}" if oos_list else ""
            await msg.edit_text(
                f"✅ Sync Complete (`{res.get('status')}`): `{res.get('products_synced')}/{res.get('products_total')}`{oos_note}",
                parse_mode="Markdown",
            )

        asyncio.create_task(_bg())
    elif action == "pause":
        await rt.account_manager.set_purchases_paused(True, reason="Paused from Admin Panel")
        await query.edit_message_reply_markup(reply_markup=admin_panel_keyboard(paused=True))
        await query.message.reply_text("⏸️ Fulfillment queue paused!")
    elif action == "resume":
        resumed = await rt.order_engine.resume_paused_orders()
        await query.edit_message_reply_markup(reply_markup=admin_panel_keyboard(paused=False))
        await query.message.reply_text(f"▶️ Fulfillment queue resumed! Re-queued: `{resumed}`", parse_mode="Markdown")
    elif action == "heal":
        msg = await query.message.reply_text("🩺 Sabhi 5 accounts ka health & balance check chal raha hai...")

        async def _bg_heal():
            lines = ["🩺 *Account Health Results*", ""]
            for aid in range(1, rt.config.max_accounts + 1):
                res = await rt.account_manager.refresh_account_health(aid)
                icon = "🟢" if res.get("healthy") else "🔴"
                lines.append(f"{icon} Acc #{aid}: Bal `₹{res.get('balance', 0):.2f}` | {res.get('reason', '')}")
            await msg.edit_text("\n".join(lines), parse_mode="Markdown")

        asyncio.create_task(_bg_heal())
    elif action == "buy":
        await show_categories(query.message, context)


# =========================
# EXISTING MANUAL BUY & DEBUG WORKFLOWS (PRESERVED & FIXED)
# =========================

async def buy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    if context.args and context.args[0].isdigit():
        acc_num = int(context.args[0])
        if 1 <= acc_num <= rt.config.max_accounts:
            context.user_data["active_account_id"] = acc_num
    await show_categories(update.effective_message, context)


async def screenshot_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    acc_id, _ = _parse_account_arg(context.args or [], rt.config.max_accounts, default_acc=1)
    storage_path = await rt.account_manager.get_session_path(acc_id)

    msg = await update.effective_message.reply_text(
        f"📸 Taking live screenshot for Account #{acc_id}..."
    )
    success, photo_path, err = await take_manual_screenshot(storage_path)
    if success and photo_path and os.path.exists(photo_path):
        with open(photo_path, "rb") as photo:
            await context.bot.send_photo(
                chat_id=update.effective_chat.id,
                photo=photo,
                caption=f"📸 Current Browser Screenshot (Account #{acc_id})",
            )
        await msg.delete()
    else:
        await msg.edit_text(f"❌ Screenshot failed: {err}")


async def category_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()
    rt = _get_runtime(context)

    try:
        catalog = load_catalog()
        categories = list(catalog.keys())
        index = int(query.data.split(":", 1)[1])
        category = categories[index]
        apps = catalog[category]

        stock_report = await rt.catalog_sync.get_stock_report()
        context.user_data["category"] = category
        context.user_data["screen"] = "apps"

        await query.edit_message_text(
            f"📂 Category: {category}\n"
            "_(🟢 In Stock | 🟡 Partial | 🔴 Out of Stock)_\n\n"
            "Choose an app:",
            reply_markup=app_keyboard(apps, status_by_keyword=stock_report["status_by_keyword"]),
            parse_mode="Markdown",
        )
    except Exception:
        await query.edit_message_text("Catalog error. Please try /buy again.")


async def app_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()
    rt = _get_runtime(context)

    try:
        catalog = load_catalog()
        category = context.user_data.get("category")
        apps = catalog[category]
        names = list(apps.keys())
        index = int(query.data.split(":", 1)[1])
        app_name = names[index]
        app_info = apps[app_name]

        if isinstance(app_info, dict):
            fallback_values = app_info.get("values", [])
            keyword = app_info.get("keyword", app_name.lower().replace(" ", "-"))
        else:
            fallback_values = app_info
            keyword = app_name.lower().replace(" ", "-")

        product_url = f"{rt.config.rooter_base_url}/product/{keyword}"
        acc_id, storage_path = await _pick_manual_storage_path(
            rt, context.user_data.get("active_account_id")
        )

        await query.edit_message_text(
            f"🔎 Scanning live In-Stock packs & Top-up options for **{app_name}** (Acc #{acc_id})...\n"
            "Please wait 3-4 seconds...",
            parse_mode="Markdown",
        )

        live_data = await fetch_live_denominations(product_url, storage_path)
        live_options = live_data.get("options", [])
        oos_options = live_data.get("oos_options", [])
        oos_count = live_data.get("out_of_stock_count", len(oos_options))
        allow_custom = live_data.get("allow_custom", False)
        is_topup_mode = live_data.get("is_topup_mode", False)

        if not live_options and not allow_custom:
            if oos_count > 0:
                oos_preview = ", ".join(oos_options[:10])
                await query.edit_message_text(
                    f"🔴 **{app_name} is currently OUT OF STOCK!**\n\n"
                    f"Rooter par iske saare `{oos_count}` packs abhi Out of Stock hain:\n"
                    f"`{oos_preview}`",
                    reply_markup=InlineKeyboardMarkup([[button("⬅️ Back to apps", "back:apps")]]),
                    parse_mode="Markdown",
                )
                return
            live_options = [
                {"label": f"₹{v}", "value": str(v), "display": f"₹{v}"}
                for v in fallback_values
            ]

        context.user_data["app"] = app_name
        context.user_data["keyword"] = keyword
        context.user_data["live_options"] = live_options
        context.user_data["allow_custom"] = allow_custom
        context.user_data["is_topup_mode"] = is_topup_mode
        context.user_data["active_account_id"] = acc_id
        context.user_data["screen"] = "values"

        mode_badge = "➕ Mode: Direct Top-Up (UID)" if is_topup_mode else "🎟️ Mode: Gift Voucher"
        oos_note = ""
        if oos_count > 0:
            oos_preview = ", ".join(oos_options[:6])
            more = f" +{oos_count - 6} more" if oos_count > 6 else ""
            oos_note = f"\n🔴 *Out of Stock ({oos_count}):* `{oos_preview}{more}`"
            if not live_options and allow_custom:
                oos_note += "\n⚠️ *Note:* Fixed packs OOS hain; Custom Amount box available hai."

        await query.edit_message_text(
            f"📱 **App:** {app_name} (Acc #{acc_id})\n"
            f"{mode_badge}{oos_note}\n\n"
            "👇 Choose an **IN-STOCK** denomination below:",
            reply_markup=value_keyboard(live_options, allow_custom=allow_custom),
            parse_mode="Markdown",
        )
    except Exception as e:
        logger.error("App callback error: %s", e)
        await query.edit_message_text("Selection error. Please use /buy to restart.")


async def value_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()
    rt = _get_runtime(context)

    try:
        data = query.data.split(":", 1)[1]
        if data == "custom":
            context.user_data["screen"] = "waiting_custom_value"
            context.user_data["is_custom"] = True
            await query.edit_message_text(
                "✍️ **Custom Amount Entry**\n\n"
                "Please type and send the exact amount you want to buy (e.g. `15`, `50`, `250`) in chat:",
                parse_mode="Markdown",
            )
            return

        live_options = context.user_data.get("live_options", [])
        index = int(data)
        selected_opt = live_options[index]

        if isinstance(selected_opt, dict):
            val_str = str(selected_opt.get("value", ""))
            label_str = selected_opt.get("label", val_str)
            display_str = selected_opt.get("display", label_str)
        else:
            val_str = str(selected_opt)
            label_str = f"₹{val_str}"
            display_str = label_str

        context.user_data["value"] = val_str
        context.user_data["selected_label"] = label_str
        context.user_data["is_custom"] = False
        context.user_data["screen"] = "confirmation"

        category = context.user_data.get("category")
        app_name = context.user_data.get("app")
        acc_id = context.user_data.get("active_account_id", 1)

        await query.edit_message_text(
            "🧾 **Please review your selection:**\n\n"
            f"• **Category:** {category}\n"
            f"• **App:** {app_name}\n"
            f"• **Selected Pack:** {display_str}\n"
            f"• **Account:** `#{acc_id}`\n"
            f"• **Mode:** `{'DRY RUN' if rt.config.dry_run else 'LIVE'}`\n\n"
            "Press **Confirm** to proceed to checkout.",
            reply_markup=confirmation_keyboard(dry_run=rt.config.dry_run),
            parse_mode="Markdown",
        )
    except Exception:
        await query.edit_message_text("Selection error. Please use /buy to restart.")


async def handle_text_inputs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)

    text = update.message.text.strip()
    screen = context.user_data.get("screen")

    if screen == "waiting_custom_value":
        if not text.replace(".", "", 1).isdigit():
            await update.message.reply_text("❌ Please enter a valid numeric amount (e.g. 50):")
            return

        context.user_data["value"] = text
        context.user_data["selected_label"] = f"Custom ₹{text}"
        context.user_data["is_custom"] = True
        context.user_data["screen"] = "confirmation"

        category = context.user_data.get("category")
        app_name = context.user_data.get("app")
        acc_id = context.user_data.get("active_account_id", 1)

        await update.message.reply_text(
            "🧾 **Please review your custom selection:**\n\n"
            f"• **Category:** {category}\n"
            f"• **App:** {app_name}\n"
            f"• **Custom Amount:** ₹{text}\n"
            f"• **Account:** `#{acc_id}`\n"
            f"• **Mode:** `{'DRY RUN' if rt.config.dry_run else 'LIVE'}`\n\n"
            "Press **Confirm** to proceed to checkout.",
            reply_markup=confirmation_keyboard(dry_run=rt.config.dry_run),
            parse_mode="Markdown",
        )

    elif screen == "waiting_uid":
        future = context.user_data.get("uid_future")
        if future and not future.done():
            future.set_result(text)
            context.user_data["screen"] = "processing"
            await update.message.reply_text(
                f"✅ Input `{text}` received! Sending to browser and verifying...",
                parse_mode="Markdown",
            )


async def back_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()
    rt = _get_runtime(context)
    destination = query.data.split(":", 1)[1]

    try:
        catalog = load_catalog()
        category = context.user_data.get("category")

        if destination == "categories":
            await query.edit_message_text(
                "Choose a category:",
                reply_markup=category_keyboard(catalog),
            )
            context.user_data["screen"] = "categories"
        elif destination == "apps":
            stock_report = await rt.catalog_sync.get_stock_report()
            await query.edit_message_text(
                f"📂 Category: {category}\n\nChoose an app:",
                reply_markup=app_keyboard(catalog[category], status_by_keyword=stock_report["status_by_keyword"]),
            )
            context.user_data["screen"] = "apps"
        elif destination == "values":
            app_name = context.user_data.get("app")
            live_options = context.user_data.get("live_options", [])
            allow_custom = context.user_data.get("allow_custom", False)
            await query.edit_message_text(
                f"📱 App: {app_name}\n\nChoose an IN-STOCK denomination:",
                reply_markup=value_keyboard(live_options, allow_custom=allow_custom),
            )
            context.user_data["screen"] = "values"
    except Exception:
        await query.edit_message_text("Your selection expired. Please use /buy again.")


async def cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()
    context.user_data.clear()
    await query.edit_message_text("❌ Selection cleared.")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    mode = "TEST MODE (DRY_RUN)" if rt.config.dry_run else "LIVE MODE"
    paused, pause_reason = await rt.account_manager.is_purchases_paused()
    accounts = await rt.account_manager.list_accounts_summary()
    healthy = sum(1 for a in accounts if a["is_active"] and a["is_healthy"])
    sync_info = await rt.catalog_sync.get_sync_status()
    stock = await rt.catalog_sync.get_stock_report()
    async with rt.db.session_factory() as session:
        g_margin = await get_global_margin(session)

    await update.effective_message.reply_text(
        "🤖 *Rooter Fulfillment System Status*\n\n"
        f"• **Mode:** `{mode}`\n"
        f"• **Fulfillment Queue:** `{'PAUSED' if paused else 'ACTIVE'}`"
        + (f" ({pause_reason})" if paused and pause_reason else "")
        + f"\n• **Healthy Accounts:** `{healthy}/{len(accounts)}`\n"
        f"• **Global Margin:** `{g_margin}%`\n"
        f"• **Stock:** 🟢 `{len(stock['in_stock'])}` | 🟡 `{len(stock['partial'])}` | 🔴 `{len(stock['out_of_stock'])}` OOS\n"
        f"• **Last Catalog Sync:** `{sync_info['last_successful_sync_at'] or 'Never'}`"
        f" ({'STALE' if sync_info['is_stale'] else 'FRESH'})",
        parse_mode="Markdown",
    )


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    future = context.user_data.get("purchase_future")
    if future and not future.done():
        future.set_result(False)
    uid_future = context.user_data.get("uid_future")
    if uid_future and not uid_future.done():
        uid_future.cancel()
    otp_future = context.user_data.get("otp_future")
    if otp_future and not otp_future.done():
        otp_future.cancel()
    context.user_data.clear()
    await update.effective_message.reply_text("❌ Ongoing process and selection cleared.")


async def inspect_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    message = await update.effective_message.reply_text("🔎 Rooter website inspect ho rahi hai...")
    try:
        result = await inspect_rooter()
        lines = [
            f"Rooter inspection complete\nHTTP status: {result['status']}\nProducts found: {len(result.get('products', []))}"
        ]
        for item in result.get("products", [])[:25]:
            lines.append(f"- {item['name']}: {item['url']}")
        await message.edit_text("\n".join(lines)[:4000])
    except Exception as e:
        await message.edit_text(f"Inspection failed: {str(e)[:200]}")


async def product_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    message = update.effective_message
    if not context.args:
        await message.reply_text("Usage:\n/product https://shop.rooter.gg/product/bgmi-uc-purchase")
        return

    product_url = " ".join(context.args).strip()
    status_message = await message.reply_text("🔎 Product inspect ho raha hai...")
    _, storage_path = await _pick_manual_storage_path(rt)

    try:
        result = await inspect_product(product_url, storage_path=storage_path)
        lines = [
            f"🛍️ Product: {result['title']}",
            f"🔗 URL: {result['url']}",
            f"📦 Stock: {result['stock_status']}",
            "",
            "💎 AVAILABLE PACKS & DISCOUNTS:",
        ]

        for option in result["options"][:45]:
            disabled = " [OUT/DISABLED]" if option["disabled"] else ""
            lines.append(
                f"• {option['denomination']} (Pay ₹{option['payable_price_candidate']}) {disabled} | {option['stock_status']}"
            )

        output = "\n".join(lines)
        for start_idx in range(0, len(output), 3900):
            chunk = output[start_idx : start_idx + 3900]
            if start_idx == 0:
                await status_message.edit_text(chunk)
            else:
                await message.reply_text(chunk)
    except Exception as e:
        await status_message.edit_text(f"Product inspection failed: {str(e)[:200]}")


async def confirm_purchase(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()
    rt = _get_runtime(context)

    app_name = context.user_data.get("app")
    target_value = context.user_data.get("value")
    selected_label = context.user_data.get("selected_label", target_value)
    is_custom = context.user_data.get("is_custom", False)
    keyword = context.user_data.get(
        "keyword", app_name.lower().replace(" ", "-") if app_name else ""
    )

    if not app_name or not target_value:
        await query.edit_message_text("Selection expired. Use /buy to start again.")
        return

    acc_id, storage_path = await _pick_manual_storage_path(
        rt, context.user_data.get("active_account_id")
    )

    mode_label = "DRY RUN" if rt.config.dry_run else "LIVE"
    await query.edit_message_text(
        f"🚀 Initiating {mode_label} purchase for {app_name} ({selected_label}) via Account #{acc_id}..."
    )

    product_url = f"{rt.config.rooter_base_url}/product/{keyword}"
    chat_id = update.effective_chat.id
    loop = asyncio.get_running_loop()
    confirm_future = loop.create_future()
    context.user_data["purchase_future"] = confirm_future
    notified_any = False

    async def status_callback(text, photo_path=None, ask_confirmation=False):
        nonlocal notified_any
        notified_any = True
        try:
            reply_markup = None
            if ask_confirmation:
                reply_markup = InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ Confirm & Pay Now", callback_data="buy_final:yes")],
                    [InlineKeyboardButton("❌ Cancel Purchase", callback_data="buy_final:no")],
                ])

            if photo_path and os.path.exists(photo_path):
                with open(photo_path, "rb") as photo:
                    await context.bot.send_photo(
                        chat_id=chat_id,
                        photo=photo,
                        caption=text[:1000],
                        reply_markup=reply_markup,
                        parse_mode="Markdown",
                    )
            else:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_markup=reply_markup,
                    parse_mode="Markdown",
                )
        except Exception:
            try:
                await context.bot.send_message(chat_id=chat_id, text=text)
            except Exception as e:
                logger.error("Status update error: %s", e)

    async def uid_input_callback(prompt_msg=None):
        uid_fut = loop.create_future()
        context.user_data["uid_future"] = uid_fut
        context.user_data["screen"] = "waiting_uid"
        msg = prompt_msg or (
            "🎮 Game ID / UID Required!\n"
            "Please type and send your Game ID / UID right now in chat:"
        )
        await context.bot.send_message(chat_id=chat_id, text=msg, parse_mode="Markdown")
        return await uid_fut

    async def task_wrapper():
        try:
            result = await purchase_product(
                product_url=product_url,
                target_value=target_value,
                storage_path=storage_path,
                status_callback=status_callback,
                confirm_future=confirm_future,
                uid_input_callback=uid_input_callback,
                is_custom=is_custom,
                selected_label=selected_label,
                dry_run=rt.config.dry_run,
                strict_topup_manual_review=rt.config.strict_topup_manual_review,
            )
            if not notified_any and result and not result.get("success"):
                await status_callback(
                    f"❌ Purchase stopped (`{result.get('error_code', 'FAILED')}`): "
                    f"{result.get('error', 'Unknown error')}",
                    photo_path=result.get("screenshot_path"),
                )
        except Exception as e:
            await status_callback(f"❌ Critical crash during purchase: {str(e)}")

    asyncio.create_task(task_wrapper())


async def final_buy_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return

    future = context.user_data.get("purchase_future")
    if not future or future.done():
        await query.answer("Transaction expired or already processed.", show_alert=True)
        return

    action = query.data.split(":")[1]

    if action == "yes":
        future.set_result(True)
        await query.answer("Proceeding with payment...")
        try:
            await query.edit_message_caption(
                caption="✅ Payment Confirmed! Proceeding with purchase..."
            )
        except Exception:
            await query.edit_message_text(
                text="✅ Payment Confirmed! Proceeding with purchase..."
            )
    else:
        future.set_result(False)
        await query.answer("Payment cancelled.")
        try:
            await query.edit_message_caption(
                caption="❌ Payment Cancelled! Aborting purchase."
            )
        except Exception:
            await query.edit_message_text(
                text="❌ Payment Cancelled! Aborting purchase."
            )


def build_telegram_application(runtime: Optional[RuntimeServices] = None) -> Application:
    rt = runtime or get_runtime()
    load_catalog()

    app = Application.builder().token(rt.config.telegram_bot_token).build()
    app.bot_data["config"] = rt.config
    app.bot_data["runtime"] = rt

    # Core & existing preserved commands
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("panel", panel_command))
    app.add_handler(CommandHandler("dashboard", panel_command))
    app.add_handler(CommandHandler("buy", buy))
    app.add_handler(CommandHandler("screenshot", screenshot_command))
    app.add_handler(CommandHandler("screen", screenshot_command))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CommandHandler("inspect", inspect_command))
    app.add_handler(CommandHandler("product", product_command))
    app.add_handler(CommandHandler("cookie", cookie_command))
    app.add_handler(CommandHandler("cookies", cookie_command))
    app.add_handler(CommandHandler("logout", logout_command))

    # V2 Auth + Multi-account + Stock + Stats + Pricing + Order Management commands
    app.add_handler(CommandHandler("login", login_command))
    app.add_handler(CommandHandler("otp", otp_command))
    app.add_handler(CommandHandler("accounts", accounts_command))
    app.add_handler(CommandHandler("balance", balance_command))
    app.add_handler(CommandHandler("lowbalance", lowbalance_command))
    app.add_handler(CommandHandler("heal", heal_command))
    app.add_handler(CommandHandler("refresh", heal_command))
    app.add_handler(CommandHandler("stock", stock_command))
    app.add_handler(CommandHandler("oos", oos_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("margin", margin_command))
    app.add_handler(CommandHandler("sync", sync_command))
    app.add_handler(CommandHandler("testorder", testorder_command))
    app.add_handler(CommandHandler("orders", orders_command))
    app.add_handler(CommandHandler("order", order_detail_command))
    app.add_handler(CommandHandler("resolve", resolve_command))
    app.add_handler(CommandHandler("pause", pause_command))
    app.add_handler(CommandHandler("resume", resume_command))

    # Existing + Panel interactive callbacks
    app.add_handler(CallbackQueryHandler(panel_callback, pattern=r"^panel:"))
    app.add_handler(CallbackQueryHandler(category_callback, pattern=r"^cat:"))
    app.add_handler(CallbackQueryHandler(app_callback, pattern=r"^app:"))
    app.add_handler(CallbackQueryHandler(value_callback, pattern=r"^val:"))
    app.add_handler(CallbackQueryHandler(back_callback, pattern=r"^back:"))
    app.add_handler(CallbackQueryHandler(confirm_purchase, pattern=r"^confirm:buy$"))
    app.add_handler(CallbackQueryHandler(cancel_callback, pattern=r"^cancel$"))
    app.add_handler(CallbackQueryHandler(final_buy_callback, pattern=r"^buy_final:"))

    app.add_handler(MessageHandler(filters.Document.ALL, handle_document_upload))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_inputs))

    return app


def main():
    """Standalone Telegram-only fallback entrypoint."""
    rt = get_runtime()

    async def _post_init(_app: Application):
        await rt.start()

    async def _post_shutdown(_app: Application):
        await rt.stop()

    app = build_telegram_application(rt)
    app.post_init = _post_init
    app.post_shutdown = _post_shutdown
    logger.info("Starting Rooter Gift Card Bot (Telegram-only mode)")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
