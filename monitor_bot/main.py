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
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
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


async def _set_low_balance_threshold(rt: RuntimeServices, value: float) -> float:
    clean = max(0.0, round(float(value), 2))
    async with rt.db.session_factory() as session:
        row = await session.get(AppSetting, "low_balance_threshold")
        if row:
            row.value = str(clean)
        else:
            session.add(AppSetting(key="low_balance_threshold", value=str(clean)))
        await session.commit()
    return clean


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


# =========================
# PRE-LOADED NESTED BUTTON MENUS (ZERO COMMAND TYPING)
# =========================

def main_menu_keyboard(paused: bool = False):
    queue_label = "▶️ Queue: PAUSED" if paused else "⚙️ Queue Controls"
    return InlineKeyboardMarkup([
        [button("🛍️ Buy Gift Card / Top-Up", "menu:buy")],
        [button("🏦 Accounts & Auth", "menu:auth"), button("📸 Screen & Status", "menu:screen")],
        [button("📦 Stock & Price Sync", "menu:stock"), button("💹 Margin Settings", "menu:margin")],
        [button("🧾 Orders & Profit", "menu:orders"), button(queue_label, "menu:queue")],
    ])


def auth_menu_keyboard():
    return InlineKeyboardMarkup([
        [button("📋 View All 5 Accounts", "act:accounts")],
        [button("📱 Mobile OTP Login", "pick:login"), button("🍪 Cookie / Token", "pick:cookie")],
        [button("💰 Set Balance", "pick:balance"), button("🩺 Heal / Refresh", "pick:heal")],
        [button("🔓 Logout Account", "pick:logout")],
        [button("⬅️ Main Menu", "menu:home")],
    ])


def screen_menu_keyboard():
    return InlineKeyboardMarkup([
        [button("📊 System Status", "act:status")],
        [button("📸 Live Screenshot (Acc 1–5)", "pick:screen")],
        [button("🔍 Inspect Rooter Home", "act:inspect")],
        [button("⬅️ Main Menu", "menu:home")],
    ])


def stock_menu_keyboard():
    return InlineKeyboardMarkup([
        [button("📦 Full Stock Report", "act:stock"), button("🔴 Only Out-of-Stock", "act:oos")],
        [button("🔄 Sync All Prices Now", "act:sync")],
        [button("⬅️ Main Menu", "menu:home")],
    ])


def margin_menu_keyboard():
    return InlineKeyboardMarkup([
        [button("0%", "mset:0"), button("0.5%", "mset:0.5"), button("1%", "mset:1"), button("1.5%", "mset:1.5")],
        [button("2%", "mset:2"), button("2.5%", "mset:2.5"), button("3%", "mset:3"), button("5%", "mset:5")],
        [button("✍️ Custom Global %", "act:margin_custom")],
        [button("🎯 Product-Wise Margin", "act:margin_product")],
        [button("⬅️ Main Menu", "menu:home")],
    ])


def orders_menu_keyboard():
    return InlineKeyboardMarkup([
        [button("📊 Profit & Sales Stats", "act:stats")],
        [button("📋 Recent Orders", "act:orders"), button("⚠️ Manual Review", "act:orders_review")],
        [button("⬅️ Main Menu", "menu:home")],
    ])


def queue_menu_keyboard(paused: bool = False):
    toggle = (
        button("▶️ Resume Queue Now", "act:resume")
        if paused
        else button("⏸️ Pause Queue Now", "act:pause")
    )
    return InlineKeyboardMarkup([
        [toggle],
        [button("⚠️ Low Bal ₹200", "lowbal:200"), button("₹500", "lowbal:500"), button("₹1000", "lowbal:1000"), button("₹2000", "lowbal:2000")],
        [button("❌ Cancel Ongoing Task", "act:cancel_task")],
        [button("⬅️ Main Menu", "menu:home")],
    ])


def account_picker_keyboard(action: str, max_accounts: int = 5, include_all: bool = False, back_target: str = "menu:auth"):
    rows = []
    row = []
    for i in range(1, max_accounts + 1):
        label = f"Acc #{i} (Res)" if (i == max_accounts and max_accounts >= 5) else f"Acc #{i}"
        row.append(button(label, f"accpick:{action}:{i}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if include_all:
        rows.append([button("🩺 Check ALL 5 Accounts", f"accpick:{action}:all")])
    rows.append([button("⬅️ Back", back_target), button("🏠 Main Menu", "menu:home")])
    return InlineKeyboardMarkup(rows)


def back_home_keyboard(back_target: str = "menu:home"):
    if back_target == "menu:home":
        return InlineKeyboardMarkup([[button("🏠 Main Menu", "menu:home")]])
    return InlineKeyboardMarkup([[button("⬅️ Back", back_target), button("🏠 Main Menu", "menu:home")]])


def cancel_input_keyboard(back_target: str = "menu:home"):
    return InlineKeyboardMarkup([[button("❌ Cancel & Back", back_target)]])


def category_keyboard(catalog):
    rows = [
        [button(f"🎁 {name}", f"cat:{index}")]
        for index, name in enumerate(catalog.keys())
    ]
    rows.append([button("🏠 Main Menu", "menu:home")])
    return InlineKeyboardMarkup(rows)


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


async def _build_home_summary(rt: RuntimeServices) -> tuple[str, bool]:
    paused, pause_reason = await rt.account_manager.is_purchases_paused()
    accounts = await rt.account_manager.list_accounts_summary()
    healthy = sum(1 for a in accounts if a["is_active"] and a["is_healthy"])
    total_avail = sum(a["available_balance"] for a in accounts)
    stock = await rt.catalog_sync.get_stock_report()
    async with rt.db.session_factory() as session:
        g_margin = await get_global_margin(session)

    mode = "DRY RUN" if rt.config.dry_run else "LIVE"
    text = (
        "🎛️ *Rooter Fulfillment Admin Panel*\n\n"
        f"• **Mode:** `{mode}` | **Queue:** `{'PAUSED' if paused else 'ACTIVE'}`\n"
        f"• **Accounts:** `{healthy}/{len(accounts)}` healthy | **Pool:** `₹{total_avail:.2f}`\n"
        f"• **Margin:** `{g_margin}%`\n"
        f"• **Stock:** 🟢 `{len(stock['in_stock'])}` | 🟡 `{len(stock['partial'])}` | 🔴 `{len(stock['out_of_stock'])}` OOS"
    )
    if paused and pause_reason:
        text += f"\n• **Pause Reason:** _{pause_reason}_"
    text += "\n\n👇 Koi bhi category choose karo:"
    return text, paused


async def show_categories(message, context, edit: bool = False):
    catalog = load_catalog()
    active_acc = context.user_data.get("active_account_id")
    context.user_data.clear()
    if active_acc:
        context.user_data["active_account_id"] = active_acc
    context.user_data["screen"] = "categories"
    text = "🎁 *Rooter Gift Card & Top-Up*\n\nChoose a category:"
    kb = category_keyboard(catalog)
    if edit:
        await message.edit_text(text, reply_markup=kb, parse_mode="Markdown")
    else:
        await message.reply_text(text, reply_markup=kb, parse_mode="Markdown")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    context.user_data.pop("screen", None)
    text, paused = await _build_home_summary(rt)
    await update.effective_message.reply_text(
        text,
        reply_markup=main_menu_keyboard(paused=paused),
        parse_mode="Markdown",
    )


async def panel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await start(update, context)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    paused, _ = await rt.account_manager.is_purchases_paused()
    help_text = (
        "🤖 *Rooter Admin Panel (V2)*\n\n"
        "👉 Commands yaad rakhne ki zaroorat nahi — bas `/start` bhejo aur buttons se sab control karo!\n\n"
        "⚡ *Quick Slash Shortcuts (optional):*\n"
        "• `/start` or `/panel` — Main Button Menu\n"
        "• `/buy` — Gift Card / Top-Up Buy\n"
        "• `/accounts` / `/heal` / `/login` / `/cookie`\n"
        "• `/stock` / `/oos` / `/sync` / `/margin`\n"
        "• `/stats` / `/orders` / `/order <id>` / `/resolve`\n"
        "• `/screen [acc]` / `/status` / `/pause` / `/resume` / `/cancel`"
    )
    await update.effective_message.reply_text(
        help_text,
        reply_markup=main_menu_keyboard(paused=paused),
        parse_mode="Markdown",
    )


# =========================
# SHARED TEXT BUILDERS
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
            custom_tag = " _(Custom box visible)_" if item["allow_custom"] else ""
            lines.append(f"• *{item['name']}* (`{item['keyword']}`){custom_tag}")
        lines.append("")
    else:
        lines.append("✅ Koi bhi product completely Out of Stock nahi hai!\n")

    if partial:
        lines.append("🟡 *PARTIALLY OUT OF STOCK:*")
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
        lines.append("\n_(All products currently use Global Margin)_")
    lines.append("\n👇 Quick-tap percentage select karo:")
    return "\n".join(lines)


async def _build_status_text(rt: RuntimeServices) -> str:
    mode = "TEST MODE (DRY_RUN)" if rt.config.dry_run else "LIVE MODE"
    paused, pause_reason = await rt.account_manager.is_purchases_paused()
    accounts = await rt.account_manager.list_accounts_summary()
    healthy = sum(1 for a in accounts if a["is_active"] and a["is_healthy"])
    sync_info = await rt.catalog_sync.get_sync_status()
    stock = await rt.catalog_sync.get_stock_report()
    async with rt.db.session_factory() as session:
        g_margin = await get_global_margin(session)

    return (
        "🤖 *Rooter Fulfillment System Status*\n\n"
        f"• **Mode:** `{mode}`\n"
        f"• **Fulfillment Queue:** `{'PAUSED' if paused else 'ACTIVE'}`"
        + (f" ({pause_reason})" if paused and pause_reason else "")
        + f"\n• **Healthy Accounts:** `{healthy}/{len(accounts)}`\n"
        f"• **Global Margin:** `{g_margin}%`\n"
        f"• **Stock:** 🟢 `{len(stock['in_stock'])}` | 🟡 `{len(stock['partial'])}` | 🔴 `{len(stock['out_of_stock'])}` OOS\n"
        f"• **Last Catalog Sync:** `{sync_info['last_successful_sync_at'] or 'Never'}`"
        f" ({'STALE' if sync_info['is_stale'] else 'FRESH'})"
    )


# =========================
# GUIDED HELPERS (FOR BOTH BUTTONS & SLASH COMMANDS)
# =========================

async def _launch_otp_login(context: ContextTypes.DEFAULT_TYPE, chat_id: int, acc_id: int, mobile: str):
    rt = _get_runtime(context)
    storage_path = await rt.account_manager.get_session_path(acc_id)
    otp_future: asyncio.Future = asyncio.get_running_loop().create_future()
    context.user_data["otp_future"] = otp_future
    context.user_data["otp_account_id"] = acc_id
    context.user_data["screen"] = "waiting_login_otp"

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
                if context.user_data.get("screen") == "waiting_login_otp":
                    context.user_data.pop("screen", None)

    asyncio.create_task(_run_login())


async def _do_cookie_import(rt: RuntimeServices, acc_id: int, raw_input: str) -> str:
    storage_path = await rt.account_manager.get_session_path(acc_id)
    success, msg = await handle_cookie_import(raw_input, None, storage_path)
    if success:
        bal_match = re.search(r"Wallet Balance:\s*₹([0-9,]+(?:\.[0-9]+)?)", msg)
        bal = float(bal_match.group(1).replace(",", "")) if bal_match else None
        is_healthy = ("Wallet Balance" in msg) or ("Session Active" in msg)
        await rt.account_manager.backup_session_to_db(
            account_id=acc_id,
            wallet_balance=bal,
            is_healthy=is_healthy,
            health_note="Imported via Cookie/Token" if is_healthy else "Cookie saved, verify login",
        )
    return f"🏦 *Account #{acc_id}*\n{msg}"


# =========================
# MENU & ACTION CALLBACK ROUTER
# =========================

async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()
    rt = _get_runtime(context)
    section = query.data.split(":", 1)[1]
    context.user_data.pop("screen", None)

    if section == "home":
        text, paused = await _build_home_summary(rt)
        await query.edit_message_text(text, reply_markup=main_menu_keyboard(paused=paused), parse_mode="Markdown")
    elif section == "buy":
        await show_categories(query.message, context, edit=True)
    elif section == "auth":
        await query.edit_message_text(
            "🏦 *Accounts & Authentication*\n\nSelect an option:",
            reply_markup=auth_menu_keyboard(),
            parse_mode="Markdown",
        )
    elif section == "screen":
        await query.edit_message_text(
            "📸 *Screenshot, Status & Debug*\n\nSelect an option:",
            reply_markup=screen_menu_keyboard(),
            parse_mode="Markdown",
        )
    elif section == "stock":
        await query.edit_message_text(
            "📦 *Stock & Price Synchronization*\n\nSelect an option:",
            reply_markup=stock_menu_keyboard(),
            parse_mode="Markdown",
        )
    elif section == "margin":
        text = await _build_margin_text(rt)
        await query.edit_message_text(text, reply_markup=margin_menu_keyboard(), parse_mode="Markdown")
    elif section == "orders":
        await query.edit_message_text(
            "🧾 *Orders & Profit Reports*\n\nSelect an option:",
            reply_markup=orders_menu_keyboard(),
            parse_mode="Markdown",
        )
    elif section == "queue":
        paused, reason = await rt.account_manager.is_purchases_paused()
        low_lim = await _get_low_balance_threshold(rt)
        txt = (
            "⚙️ *Queue & Safety Controls*\n\n"
            f"• **Status:** `{'PAUSED' if paused else 'ACTIVE'}`"
            + (f" ({reason})" if paused and reason else "")
            + f"\n• **Low Balance Alert:** `₹{low_lim:.0f}`\n\nSelect an action:"
        )
        await query.edit_message_text(txt, reply_markup=queue_menu_keyboard(paused=paused), parse_mode="Markdown")


async def pick_account_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()
    rt = _get_runtime(context)
    action = query.data.split(":", 1)[1]

    titles = {
        "login": ("📱 *Mobile OTP Login*\n\nKaunsa account login karna hai?", False, "menu:auth"),
        "cookie": ("🍪 *Cookie / Token Import*\n\nKaunse account mein import karna hai?", False, "menu:auth"),
        "balance": ("💰 *Set Wallet Balance*\n\nKaunse account ka balance set karna hai?", False, "menu:auth"),
        "heal": ("🩺 *Health & Balance Check*\n\nKaunsa account check karna hai?", True, "menu:auth"),
        "logout": ("🔓 *Logout Account*\n\nKaunsa account logout karna hai?", False, "menu:auth"),
        "screen": ("📸 *Live Browser Screenshot*\n\nKaunse account ka screenshot lena hai?", False, "menu:screen"),
    }
    title, include_all, back_target = titles.get(action, ("Choose an account:", False, "menu:home"))
    await query.edit_message_text(
        title,
        reply_markup=account_picker_keyboard(
            action=action,
            max_accounts=rt.config.max_accounts,
            include_all=include_all,
            back_target=back_target,
        ),
        parse_mode="Markdown",
    )


async def accpick_execute_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()
    rt = _get_runtime(context)
    _, action, target = query.data.split(":", 2)

    if action == "login":
        acc_id = int(target)
        context.user_data["screen"] = "waiting_login_mobile"
        context.user_data["target_account_id"] = acc_id
        await query.edit_message_text(
            f"📱 *OTP Login — Account #{acc_id}*\n\n"
            "Ab seedha apna 10-digit mobile number chat mein bhejo (e.g. `9876543210`):",
            reply_markup=cancel_input_keyboard("menu:auth"),
            parse_mode="Markdown",
        )
    elif action == "cookie":
        acc_id = int(target)
        context.user_data["screen"] = "waiting_cookie_input"
        context.user_data["target_account_id"] = acc_id
        await query.edit_message_text(
            f"🍪 *Cookie / Token Import — Account #{acc_id}*\n\n"
            "Ab seedha apna `user_auth` token / JSON paste kar ke bhejo, ya `.json` cookie file upload kar do:",
            reply_markup=cancel_input_keyboard("menu:auth"),
            parse_mode="Markdown",
        )
    elif action == "balance":
        acc_id = int(target)
        context.user_data["screen"] = "waiting_balance_amount"
        context.user_data["target_account_id"] = acc_id
        await query.edit_message_text(
            f"💰 *Set Balance — Account #{acc_id}*\n\n"
            "Ab seedha naya balance amount bhejo (e.g. `2500`):",
            reply_markup=cancel_input_keyboard("menu:auth"),
            parse_mode="Markdown",
        )
    elif action == "logout":
        acc_id = int(target)
        await rt.account_manager.clear_account_session(acc_id)
        await query.edit_message_text(
            f"🔓 **Account #{acc_id} logged out!** Session file & DB backup clear ho gaya.",
            reply_markup=back_home_keyboard("menu:auth"),
            parse_mode="Markdown",
        )
    elif action == "heal":
        acc_ids = list(range(1, rt.config.max_accounts + 1)) if target == "all" else [int(target)]
        await query.edit_message_text(
            f"🩺 Checking live session & balance for account(s): {', '.join(map(str, acc_ids))}..."
        )

        async def _bg_heal():
            lines = ["🩺 *Account Health Check Results*", ""]
            for aid in acc_ids:
                res = await rt.account_manager.refresh_account_health(aid)
                icon = "🟢" if res.get("healthy") else "🔴"
                lines.append(
                    f"{icon} *Acc #{aid}*: Bal `₹{res.get('balance', 0):.2f}` | {res.get('reason', '')}"
                )
            await query.edit_message_text(
                "\n".join(lines),
                reply_markup=back_home_keyboard("menu:auth"),
                parse_mode="Markdown",
            )

        asyncio.create_task(_bg_heal())
    elif action == "screen":
        acc_id = int(target)
        storage_path = await rt.account_manager.get_session_path(acc_id)
        await query.edit_message_text(f"📸 Taking live screenshot for Account #{acc_id}...")
        success, photo_path, err = await take_manual_screenshot(storage_path)
        if success and photo_path and os.path.exists(photo_path):
            with open(photo_path, "rb") as photo:
                await context.bot.send_photo(
                    chat_id=update.effective_chat.id,
                    photo=photo,
                    caption=f"📸 Current Browser Screenshot (Account #{acc_id})",
                    reply_markup=back_home_keyboard("menu:screen"),
                )
            await query.edit_message_text(
                f"✅ Screenshot sent for Account #{acc_id}.",
                reply_markup=back_home_keyboard("menu:screen"),
            )
        else:
            await query.edit_message_text(
                f"❌ Screenshot failed: {err}",
                reply_markup=back_home_keyboard("menu:screen"),
            )


async def action_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()
    rt = _get_runtime(context)
    action = query.data.split(":", 1)[1]

    if action == "accounts":
        await query.edit_message_text(
            await _build_accounts_text(rt),
            reply_markup=back_home_keyboard("menu:auth"),
            parse_mode="Markdown",
        )
    elif action == "status":
        await query.edit_message_text(
            await _build_status_text(rt),
            reply_markup=back_home_keyboard("menu:screen"),
            parse_mode="Markdown",
        )
    elif action == "inspect":
        await query.edit_message_text("🔎 Rooter homepage inspect ho rahi hai...")
        try:
            result = await inspect_rooter()
            lines = [
                f"🔍 *Rooter Inspection*\nHTTP: `{result['status']}` | Products: `{len(result.get('products', []))}`\n"
            ]
            for item in result.get("products", [])[:20]:
                lines.append(f"• {item['name']}")
            await query.edit_message_text(
                "\n".join(lines)[:3900],
                reply_markup=back_home_keyboard("menu:screen"),
                parse_mode="Markdown",
            )
        except Exception as e:
            await query.edit_message_text(
                f"❌ Inspection failed: {str(e)[:200]}",
                reply_markup=back_home_keyboard("menu:screen"),
            )
    elif action == "stock":
        await query.edit_message_text(
            await _build_stock_text(rt, oos_only=False),
            reply_markup=back_home_keyboard("menu:stock"),
            parse_mode="Markdown",
        )
    elif action == "oos":
        await query.edit_message_text(
            await _build_stock_text(rt, oos_only=True),
            reply_markup=back_home_keyboard("menu:stock"),
            parse_mode="Markdown",
        )
    elif action == "sync":
        await query.edit_message_text("🔄 Full catalog & live price sync background mein chal raha hai...")

        async def _bg_sync():
            res = await rt.catalog_sync.sync_all_products(trigger="telegram_menu")
            if res.get("status") == "ALREADY_RUNNING":
                await query.edit_message_text(
                    "⏳ Sync already chal raha hai.",
                    reply_markup=back_home_keyboard("menu:stock"),
                )
                return
            oos_list = res.get("oos_products", [])
            oos_note = (
                f"\n🔴 *Out of Stock ({len(oos_list)}):* {', '.join(oos_list[:8])}"
                if oos_list
                else "\n🟢 Sabhi products mein stock available hai!"
            )
            await query.edit_message_text(
                f"✅ *Catalog Sync Finished (`{res.get('status')}`)*\n"
                f"• Synced: `{res.get('products_synced')}/{res.get('products_total')}`\n"
                f"• Failed: `{res.get('products_failed')}`{oos_note}",
                reply_markup=back_home_keyboard("menu:stock"),
                parse_mode="Markdown",
            )

        asyncio.create_task(_bg_sync())
    elif action == "stats":
        await query.edit_message_text(
            await _build_stats_text(rt),
            reply_markup=back_home_keyboard("menu:orders"),
            parse_mode="Markdown",
        )
    elif action in ("orders", "orders_review"):
        flt = "MANUAL_REVIEW" if action == "orders_review" else None
        orders = await rt.order_engine.list_recent_orders(limit=10, status=flt)
        if not orders:
            msg = "✅ Koi Manual Review pending nahi hai!" if flt else "📭 Abhi tak koi exchange order nahi aaya."
        else:
            title = "⚠️ *Pending Manual Review Orders*" if flt else "📦 *Recent Orders*"
            lines = [title, ""]
            for o in orders:
                t_str = f"{o['duration_seconds']:.1f}s" if o.get("duration_seconds") is not None else "-"
                lines.append(
                    f"• `{o['external_order_id']}` | *{o['status']}* | Acc `#{o.get('account_id') or '-'}`\n"
                    f"  {o['product_name']} | ₹{o['customer_price']:.2f} | Profit ₹{o['net_profit']:.2f} | ⏱️ {t_str}"
                )
            msg = "\n".join(lines)[:3950]
        await query.edit_message_text(msg, reply_markup=back_home_keyboard("menu:orders"), parse_mode="Markdown")
    elif action == "margin_custom":
        context.user_data["screen"] = "waiting_custom_margin"
        await query.edit_message_text(
            "✍️ *Custom Global Margin %*\n\n"
            "Seedha percentage number chat mein bhejo (e.g. `1.25` ya `0`):",
            reply_markup=cancel_input_keyboard("menu:margin"),
            parse_mode="Markdown",
        )
    elif action == "margin_product":
        context.user_data["screen"] = "waiting_product_margin"
        await query.edit_message_text(
            "🎯 *Product-Specific Margin*\n\n"
            "Format mein bhejo: `<keyword> <percent|reset>`\n"
            "Example: `bgmi-uc-purchase 2.5` ya `bgmi-uc-purchase reset`",
            reply_markup=cancel_input_keyboard("menu:margin"),
            parse_mode="Markdown",
        )
    elif action == "pause":
        await rt.account_manager.set_purchases_paused(True, reason="Paused via Admin Menu")
        await query.edit_message_text(
            "⏸️ **Fulfillment Queue Paused!**",
            reply_markup=queue_menu_keyboard(paused=True),
            parse_mode="Markdown",
        )
    elif action == "resume":
        resumed = await rt.order_engine.resume_paused_orders()
        await query.edit_message_text(
            f"▶️ **Fulfillment Queue Resumed!** Re-queued: `{resumed}`",
            reply_markup=queue_menu_keyboard(paused=False),
            parse_mode="Markdown",
        )
    elif action == "cancel_task":
        future = context.user_data.get("purchase_future")
        if future and not future.done():
            future.set_result(False)
        for key in ("uid_future", "otp_future"):
            fut = context.user_data.get(key)
            if fut and not fut.done():
                fut.cancel()
        context.user_data.clear()
        await query.edit_message_text(
            "❌ Ongoing process & input state cleared.",
            reply_markup=back_home_keyboard("menu:queue"),
        )


async def margin_preset_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer("Margin updated!")
    rt = _get_runtime(context)
    val = float(query.data.split(":", 1)[1])

    async with rt.db.session_factory() as session:
        await set_global_margin(session, val)

    text = await _build_margin_text(rt)
    await query.edit_message_text(
        f"✅ *Updated to `{val}%`!*\n\n{text}",
        reply_markup=margin_menu_keyboard(),
        parse_mode="Markdown",
    )


async def lowbal_preset_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer("Low balance limit updated!")
    rt = _get_runtime(context)
    val = float(query.data.split(":", 1)[1])
    await _set_low_balance_threshold(rt, val)
    paused, _ = await rt.account_manager.is_purchases_paused()
    await query.edit_message_text(
        f"✅ Low balance alert limit set to **`₹{val:.0f}`**!",
        reply_markup=queue_menu_keyboard(paused=paused),
        parse_mode="Markdown",
    )


# =========================
# SLASH COMMANDS (ALL PRESERVED)
# =========================

async def login_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    if not context.args:
        await update.effective_message.reply_text(
            "📱 *Mobile OTP Login*\n\nKaunsa account login karna hai?",
            reply_markup=account_picker_keyboard("login", rt.config.max_accounts),
            parse_mode="Markdown",
        )
        return

    acc_id, rest = _parse_account_arg(context.args, rt.config.max_accounts, default_acc=1)
    if not rest:
        context.user_data["screen"] = "waiting_login_mobile"
        context.user_data["target_account_id"] = acc_id
        await update.effective_message.reply_text(
            f"📱 Account #{acc_id} ke liye 10-digit mobile number bhejo:",
            reply_markup=cancel_input_keyboard("menu:auth"),
        )
        return

    existing_otp = context.user_data.get("otp_future")
    if existing_otp and not existing_otp.done():
        await update.effective_message.reply_text(
            "⚠️ Ek login already OTP ke wait mein hai. OTP digits bhejo ya `/cancel` karo.",
            parse_mode="Markdown",
        )
        return

    await _launch_otp_login(context, update.effective_chat.id, acc_id, rest[0].strip())


async def otp_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: `/otp 123456`", parse_mode="Markdown")
        return

    otp_future = context.user_data.get("otp_future")
    if not otp_future or otp_future.done():
        await update.effective_message.reply_text(
            "⚠️ Koi active login OTP ka wait nahi kar raha.",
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
            "🍪 *Cookie / Token Import*\n\nKaunse account mein import karna hai?",
            reply_markup=account_picker_keyboard("cookie", rt.config.max_accounts),
            parse_mode="Markdown",
        )
        return

    acc_id = 1
    args = list(context.args)
    if len(args) >= 2 and args[0].isdigit() and 1 <= int(args[0]) <= rt.config.max_accounts:
        acc_id = int(args[0])
        args = args[1:]

    raw_input = " ".join(args).strip()
    status_msg = await update.effective_message.reply_text(
        f"🍪 Importing token/cookie for Account #{acc_id}..."
    )
    out = await _do_cookie_import(rt, acc_id, raw_input)
    await status_msg.edit_text(out, reply_markup=back_home_keyboard("menu:auth"), parse_mode="Markdown")


async def handle_document_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)

    document = update.message.document
    if not document or not document.file_name.endswith(".json"):
        return

    caption = (update.message.caption or "").strip()
    acc_id = context.user_data.get("target_account_id", 1) if context.user_data.get("screen") == "waiting_cookie_input" else 1
    cap_match = re.search(r"\b([1-9])\b", caption)
    if cap_match:
        num = int(cap_match.group(1))
        if 1 <= num <= rt.config.max_accounts:
            acc_id = num

    context.user_data.pop("screen", None)
    status_msg = await update.message.reply_text(
        f"📥 Processing uploaded cookie JSON for Account #{acc_id}..."
    )

    try:
        file = await context.bot.get_file(document.file_id)
        file_bytes = await file.download_as_bytearray()
        json_str = file_bytes.decode("utf-8")
        out = await _do_cookie_import(rt, acc_id, json_str)
        await status_msg.edit_text(out, reply_markup=back_home_keyboard("menu:auth"), parse_mode="Markdown")
    except Exception as e:
        await status_msg.edit_text(f"❌ File import error: {str(e)[:200]}")


async def logout_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    if not context.args:
        await update.effective_message.reply_text(
            "🔓 *Logout Account*\n\nKaunsa account logout karna hai?",
            reply_markup=account_picker_keyboard("logout", rt.config.max_accounts),
            parse_mode="Markdown",
        )
        return
    acc_id, _ = _parse_account_arg(context.args, rt.config.max_accounts, default_acc=1)
    ok = await rt.account_manager.clear_account_session(acc_id)
    if ok:
        await update.effective_message.reply_text(
            f"🔓 **Account #{acc_id} logged out!**",
            reply_markup=back_home_keyboard("menu:auth"),
            parse_mode="Markdown",
        )
    else:
        await update.effective_message.reply_text(f"❌ Account #{acc_id} nahi mila.")


async def accounts_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    await update.effective_message.reply_text(
        await _build_accounts_text(rt),
        reply_markup=back_home_keyboard("menu:auth"),
        parse_mode="Markdown",
    )


async def lowbalance_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    if not context.args:
        cur = await _get_low_balance_threshold(rt)
        paused, _ = await rt.account_manager.is_purchases_paused()
        await update.effective_message.reply_text(
            f"⚠️ Current Low Balance Alert Limit: `₹{cur:.2f}`",
            reply_markup=queue_menu_keyboard(paused=paused),
            parse_mode="Markdown",
        )
        return
    try:
        val = await _set_low_balance_threshold(rt, float(context.args[0]))
        await update.effective_message.reply_text(
            f"✅ Low balance alert limit set to **`₹{val:.2f}`**!",
            parse_mode="Markdown",
        )
    except ValueError:
        await update.effective_message.reply_text("❌ Valid numeric amount daalo.")


async def stock_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    await update.effective_message.reply_text(
        await _build_stock_text(rt, oos_only=False),
        reply_markup=back_home_keyboard("menu:stock"),
        parse_mode="Markdown",
    )


async def oos_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    await update.effective_message.reply_text(
        await _build_stock_text(rt, oos_only=True),
        reply_markup=back_home_keyboard("menu:stock"),
        parse_mode="Markdown",
    )


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    await update.effective_message.reply_text(
        await _build_stats_text(rt),
        reply_markup=back_home_keyboard("menu:orders"),
        parse_mode="Markdown",
    )


async def balance_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    if len(context.args or []) < 2:
        await update.effective_message.reply_text(
            "💰 *Set Balance*\n\nKaunse account ka balance set karna hai?",
            reply_markup=account_picker_keyboard("balance", rt.config.max_accounts),
            parse_mode="Markdown",
        )
        return
    try:
        acc_id = int(context.args[0])
        amount = float(context.args[1])
    except ValueError:
        await update.effective_message.reply_text("❌ Valid account number aur amount daalo.")
        return

    acc = await rt.account_manager.set_account_balance(acc_id, amount, note="Set via Telegram")
    if not acc:
        await update.effective_message.reply_text(f"❌ Account #{acc_id} not found.")
        return
    await update.effective_message.reply_text(
        f"💰 **Account #{acc.id} Balance Updated!**\n"
        f"• Total: `₹{acc.balance:.2f}`\n• Available: `₹{acc.available_balance:.2f}`",
        reply_markup=back_home_keyboard("menu:auth"),
        parse_mode="Markdown",
    )


async def heal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    args = context.args or []
    acc_ids = [int(args[0])] if (args and args[0].isdigit()) else list(range(1, rt.config.max_accounts + 1))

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
            lines.append(f"{icon} *Acc #{aid}*: Bal `₹{res['balance']:.2f}` | {res['reason']}")
    await status_msg.edit_text("\n".join(lines), reply_markup=back_home_keyboard("menu:auth"), parse_mode="Markdown")


async def margin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    args = context.args or []

    if not args:
        await update.effective_message.reply_text(
            await _build_margin_text(rt),
            reply_markup=margin_menu_keyboard(),
            parse_mode="Markdown",
        )
        return

    async with rt.db.session_factory() as session:
        if len(args) == 1:
            try:
                new_val = await set_global_margin(session, float(args[0]))
                sample_cust, sample_profit = calculate_customer_price(100.0, new_val)
                await update.effective_message.reply_text(
                    f"✅ **Global Margin Updated to `{new_val}%`!**\n"
                    f"_(Example: ₹100 → ₹{sample_cust:.2f}, Profit ₹{sample_profit:.2f})_",
                    reply_markup=margin_menu_keyboard(),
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
                await update.effective_message.reply_text(f"❌ Product keyword `{keyword}` nahi mila.", parse_mode="Markdown")
                return
            if target is None:
                await update.effective_message.reply_text(
                    f"✅ `{prod.keyword}` reset to Global Margin.", parse_mode="Markdown"
                )
            else:
                await update.effective_message.reply_text(
                    f"✅ `{prod.keyword}` custom margin set to **`{prod.margin_percent_override}%`**!",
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
                f"✅ Synced `{kw}`!\n• Status: `{res.get('stock_status')}`\n• In-stock: `{res['in_stock_count']}`/`{res['total_packs']}`",
                parse_mode="Markdown",
            )
        else:
            await msg.edit_text(f"❌ Sync failed for `{kw}`: {res.get('error')}", parse_mode="Markdown")
        return

    msg = await update.effective_message.reply_text("🔄 Full catalog & price sync background mein start ho raha hai...")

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
            reply_markup=back_home_keyboard("menu:stock"),
            parse_mode="Markdown",
        )

    asyncio.create_task(_run_sync())


async def testorder_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    args = context.args or []
    if len(args) < 2:
        await update.effective_message.reply_text(
            "Usage: `/testorder <keyword> <amount> [uid]`\n"
            "Example: `/testorder flipkart-gift-cards 10`",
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
            f"🚀 Pipeline test order queued: `{order_dict['external_order_id']}`.",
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
    await update.effective_message.reply_text(
        "\n".join(lines)[:4000],
        reply_markup=back_home_keyboard("menu:orders"),
        parse_mode="Markdown",
    )


async def order_detail_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    if not context.args:
        await update.effective_message.reply_text("Usage: `/order <order_id>`", parse_mode="Markdown")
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
            order_ref=order_ref, new_status=new_status, code=code, pin=pin, note=note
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
        f"⏸️ **Fulfillment Paused!**\nReason: _{reason}_",
        reply_markup=queue_menu_keyboard(paused=True),
        parse_mode="Markdown",
    )


async def resume_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    resumed = await rt.order_engine.resume_paused_orders()
    await update.effective_message.reply_text(
        f"▶️ **Fulfillment Resumed!**\nRe-queued paused orders: `{resumed}`",
        reply_markup=queue_menu_keyboard(paused=False),
        parse_mode="Markdown",
    )


# =========================
# MANUAL BUY & DEBUG WORKFLOWS (PRESERVED + STRICT PRICE GUARD)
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
    if not context.args:
        await update.effective_message.reply_text(
            "📸 *Live Browser Screenshot*\n\nKaunse account ka screenshot lena hai?",
            reply_markup=account_picker_keyboard("screen", rt.config.max_accounts, back_target="menu:screen"),
            parse_mode="Markdown",
        )
        return
    acc_id, _ = _parse_account_arg(context.args, rt.config.max_accounts, default_acc=1)
    storage_path = await rt.account_manager.get_session_path(acc_id)

    msg = await update.effective_message.reply_text(f"📸 Taking live screenshot for Account #{acc_id}...")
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
        await query.edit_message_text("Catalog error. Please tap /start to try again.")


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
        await query.edit_message_text("Selection error. Please tap /start to restart.")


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
                reply_markup=cancel_input_keyboard("back:values"),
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
        await query.edit_message_text("Selection error. Please tap /start to restart.")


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

    elif screen == "waiting_login_mobile":
        acc_id = context.user_data.get("target_account_id", 1)
        context.user_data.pop("screen", None)
        await _launch_otp_login(context, update.effective_chat.id, acc_id, text)

    elif screen == "waiting_login_otp":
        otp_future = context.user_data.get("otp_future")
        if otp_future and not otp_future.done():
            otp_future.set_result(text)
            acc_id = context.user_data.get("otp_account_id", 1)
            context.user_data.pop("screen", None)
            await update.message.reply_text(
                f"🔐 OTP `{text}` Account #{acc_id} ke liye bhej diya gaya hai...",
                parse_mode="Markdown",
            )

    elif screen == "waiting_cookie_input":
        acc_id = context.user_data.get("target_account_id", 1)
        context.user_data.pop("screen", None)
        status_msg = await update.message.reply_text(
            f"🍪 Importing token/cookie for Account #{acc_id}..."
        )
        out = await _do_cookie_import(rt, acc_id, text)
        await status_msg.edit_text(out, reply_markup=back_home_keyboard("menu:auth"), parse_mode="Markdown")

    elif screen == "waiting_balance_amount":
        acc_id = context.user_data.get("target_account_id", 1)
        try:
            amount = float(text.replace(",", ""))
        except ValueError:
            await update.message.reply_text("❌ Valid numeric balance bhejo (e.g. `2500`):", parse_mode="Markdown")
            return
        context.user_data.pop("screen", None)
        acc = await rt.account_manager.set_account_balance(acc_id, amount, note="Set via Admin Menu")
        await update.message.reply_text(
            f"💰 **Account #{acc.id} Balance Updated!**\n"
            f"• Total: `₹{acc.balance:.2f}`\n• Available: `₹{acc.available_balance:.2f}`",
            reply_markup=back_home_keyboard("menu:auth"),
            parse_mode="Markdown",
        )

    elif screen == "waiting_custom_margin":
        try:
            val = float(text)
            async with rt.db.session_factory() as session:
                clean = await set_global_margin(session, val)
            context.user_data.pop("screen", None)
            await update.message.reply_text(
                f"✅ **Global Margin Updated to `{clean}%`!**",
                reply_markup=margin_menu_keyboard(),
                parse_mode="Markdown",
            )
        except ValueError as e:
            await update.message.reply_text(f"❌ {e}")

    elif screen == "waiting_product_margin":
        parts = text.split()
        if len(parts) < 2:
            await update.message.reply_text(
                "❌ Format: `<keyword> <percent|reset>`\nExample: `bgmi-uc-purchase 2.5`",
                parse_mode="Markdown",
            )
            return
        kw = parts[0].strip().lower()
        val_arg = parts[1].strip().lower()
        try:
            target = None if val_arg in ("reset", "default", "clear", "none") else float(val_arg)
            async with rt.db.session_factory() as session:
                prod = await set_product_margin(session, kw, target)
            if not prod:
                await update.message.reply_text(f"❌ Product keyword `{kw}` nahi mila.", parse_mode="Markdown")
                return
            context.user_data.pop("screen", None)
            msg = (
                f"✅ `{prod.keyword}` reset to Global Margin."
                if target is None
                else f"✅ `{prod.keyword}` custom margin set to **`{prod.margin_percent_override}%`**!"
            )
            await update.message.reply_text(msg, reply_markup=margin_menu_keyboard(), parse_mode="Markdown")
        except ValueError as e:
            await update.message.reply_text(f"❌ {e}")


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
        await query.edit_message_text("Your selection expired. Tap /start to continue.")


async def cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()
    context.user_data.clear()
    await query.edit_message_text("❌ Selection cleared.", reply_markup=back_home_keyboard("menu:home"))


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    rt = _get_runtime(context)
    await update.effective_message.reply_text(
        await _build_status_text(rt),
        reply_markup=back_home_keyboard("menu:screen"),
        parse_mode="Markdown",
    )


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    future = context.user_data.get("purchase_future")
    if future and not future.done():
        future.set_result(False)
    for key in ("uid_future", "otp_future"):
        fut = context.user_data.get(key)
        if fut and not fut.done():
            fut.cancel()
    context.user_data.clear()
    await update.effective_message.reply_text(
        "❌ Ongoing process and selection cleared.",
        reply_markup=back_home_keyboard("menu:home"),
    )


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
        await query.edit_message_text("Selection expired. Tap /start to try again.")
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

    try:
        expected_price = float(str(target_value).replace(",", "").strip())
    except ValueError:
        expected_price = None

    async def status_callback(text, photo_path=None, ask_confirmation=False):
        nonlocal notified_any
        notified_any = True
        reply_markup = None
        if ask_confirmation:
            reply_markup = InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Confirm & Pay Now", callback_data="buy_final:yes")],
                [InlineKeyboardButton("❌ Cancel Purchase", callback_data="buy_final:no")],
            ])

        for parse_mode in ("Markdown", None):
            try:
                if photo_path and os.path.exists(photo_path):
                    with open(photo_path, "rb") as photo:
                        await context.bot.send_photo(
                            chat_id=chat_id,
                            photo=photo,
                            caption=text[:1000],
                            reply_markup=reply_markup,
                            parse_mode=parse_mode,
                        )
                else:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=text,
                        reply_markup=reply_markup,
                        parse_mode=parse_mode,
                    )
                return
            except Exception as e:
                if parse_mode is None:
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
            # Allow up to ₹8 platform fee tolerance on manual buy while blocking any wrong pack!
            manual_tolerance = max(float(rt.config.price_tolerance_inr), 8.0)
            result = await purchase_product(
                product_url=product_url,
                target_value=target_value,
                storage_path=storage_path,
                status_callback=status_callback,
                confirm_future=confirm_future,
                uid_input_callback=uid_input_callback,
                is_custom=is_custom,
                selected_label=selected_label,
                expected_payable_price=expected_price,
                price_tolerance=manual_tolerance,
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


async def setup_bot_commands(app: Application):
    """Pre-loads clean command shortcuts into Telegram's Menu button."""
    try:
        await app.bot.set_my_commands([
            BotCommand("start", "Open Main Button Menu"),
            BotCommand("buy", "Buy Gift Card / Game Top-Up"),
            BotCommand("accounts", "View 5 Rooter Accounts & Balances"),
            BotCommand("stock", "In-Stock & Out-of-Stock Report"),
            BotCommand("oos", "Only Out-of-Stock Products"),
            BotCommand("margin", "View / Change Profit Margin %"),
            BotCommand("stats", "Today & All-Time Profit Stats"),
            BotCommand("orders", "Recent Exchange Orders"),
            BotCommand("sync", "Sync Live Rooter Prices Now"),
            BotCommand("screen", "Take Live Browser Screenshot"),
            BotCommand("cancel", "Cancel Ongoing Task"),
        ])
        logger.info("Pre-loaded Telegram Menu commands successfully")
    except Exception as e:
        logger.warning("Could not register Telegram menu commands: %s", e)


def build_telegram_application(runtime: Optional[RuntimeServices] = None) -> Application:
    rt = runtime or get_runtime()
    load_catalog()

    app = Application.builder().token(rt.config.telegram_bot_token).build()
    app.bot_data["config"] = rt.config
    app.bot_data["runtime"] = rt

    # Slash commands (all preserved)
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

    # Nested Button Menu callbacks
    app.add_handler(CallbackQueryHandler(menu_callback, pattern=r"^menu:"))
    app.add_handler(CallbackQueryHandler(pick_account_menu_callback, pattern=r"^pick:"))
    app.add_handler(CallbackQueryHandler(accpick_execute_callback, pattern=r"^accpick:"))
    app.add_handler(CallbackQueryHandler(action_callback, pattern=r"^act:"))
    app.add_handler(CallbackQueryHandler(margin_preset_callback, pattern=r"^mset:"))
    app.add_handler(CallbackQueryHandler(lowbal_preset_callback, pattern=r"^lowbal:"))

    # Interactive Buy callbacks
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

    async def _post_init(app: Application):
        await rt.start()
        await setup_bot_commands(app)

    async def _post_shutdown(_app: Application):
        await rt.stop()

    app = build_telegram_application(rt)
    app.post_init = _post_init
    app.post_shutdown = _post_shutdown
    logger.info("Starting Rooter Gift Card Bot (Telegram-only mode)")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
