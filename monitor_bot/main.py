import os
import json
import logging
import asyncio
from pathlib import Path

from monitor_bot.rooter_client import inspect_rooter, inspect_product, perform_login, purchase_product
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from monitor_bot.config import load_config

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


def button(text, callback_data):
    return InlineKeyboardButton(text, callback_data=callback_data)


def category_keyboard(catalog):
    return InlineKeyboardMarkup([
        [button(f"🎁 {name}", f"cat:{index}")]
        for index, name in enumerate(catalog.keys())
    ])


def app_keyboard(apps):
    rows = [[button(name, f"app:{index}")] for index, name in enumerate(apps.keys())]
    rows.append([button("⬅️ Back to categories", "back:categories")])
    return InlineKeyboardMarkup(rows)


def value_keyboard(values):
    rows = [[button(f"₹{value}", f"val:{index}")] for index, value in enumerate(values)]
    rows.append([button("⬅️ Back to apps", "back:apps")])
    return InlineKeyboardMarkup(rows)


def confirmation_keyboard():
    return InlineKeyboardMarkup([
        [button("✅ Confirm Purchase (LIVE)", "confirm:buy")],
        [button("⬅️ Back to values", "back:values")],
        [button("❌ Cancel", "cancel")],
    ])


async def authorized(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = context.application.bot_data["config"]
    user = update.effective_user
    chat = update.effective_chat

    # Railway variable se comma-separated IDs read karke list banata hai
    raw_allowed = config.allowed_user_id
    try:
        allowed_users = [int(uid.strip()) for uid in raw_allowed.split(",") if uid.strip().isdigit()]
    except Exception:
        allowed_users = []

    if user is None or chat is None or user.id not in allowed_users or chat.type != "private":
        if update.callback_query:
            await update.callback_query.answer("Access denied.", show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text("Access denied.")
        return False
    return True


async def show_categories(message, context):
    catalog = load_catalog()
    context.user_data.clear()
    context.user_data["screen"] = "categories"
    await message.reply_text(
        "🎁 Rooter Gift Card Bot\n\nChoose a category:",
        reply_markup=category_keyboard(catalog),
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    await update.effective_message.reply_text(
        "Welcome to Rooter Gift Card Bot!\n\n"
        "Use /help to see all available commands.\n"
        "Use /login <number> to connect account.\n"
        "Use /buy to browse gift cards."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    
    help_text = (
        "🤖 *Rooter Gift Card Bot - Command Menu*\n\n"
        "🔐 *Authentication:*\n"
        "• `/login <mobile_number>` - Rooter account login karne ke liye\n"
        "• `/otp <otp_code>` - OTP enter karne ke liye\n"
        "• `/logout` - Saved session clear karke logout karne ke liye\n\n"
        "🛍️ *Shopping & Automation:*\n"
        "• `/buy` - Gift cards browse karne aur live purchase shuru karne ke liye\n"
        "• `/status` - Bot ka current mode check karne ke liye\n"
        "• `/cancel` - Ongoing selection ya process cancel karne ke liye\n\n"
        "🔍 *Debugging & Tools:*\n"
        "• `/inspect` - Rooter website ke elements check karne ke liye\n"
        "• `/product <url>` - Kisi specific product ka stock aur price check karne ke liye"
    )
    await update.effective_message.reply_text(help_text, parse_mode="Markdown")


async def buy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    await show_categories(update.effective_message, context)


async def category_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()

    try:
        catalog = load_catalog()
        categories = list(catalog.keys())
        index = int(query.data.split(":", 1)[1])
        category = categories[index]
        apps = catalog[category]

        context.user_data["category"] = category
        context.user_data["screen"] = "apps"

        await query.edit_message_text(
            f"Category: {category}\n\nChoose an app:",
            reply_markup=app_keyboard(apps),
        )
    except Exception:
        await query.edit_message_text("Catalog error. Please try /buy again.")


async def app_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()

    try:
        catalog = load_catalog()
        category = context.user_data.get("category")
        apps = catalog[category]
        names = list(apps.keys())
        index = int(query.data.split(":", 1)[1])
        app_name = names[index]
        app_info = apps[app_name]
        
        if isinstance(app_info, dict):
            values = app_info.get("values", [])
            keyword = app_info.get("keyword", app_name.lower().replace(" ", "-"))
        else:
            values = app_info
            keyword = app_name.lower().replace(" ", "-")

        context.user_data["app"] = app_name
        context.user_data["keyword"] = keyword
        context.user_data["screen"] = "values"

        if not values:
            await query.edit_message_text(f"No denominations configured for {app_name}.")
            return

        await query.edit_message_text(
            f"App: {app_name}\n\nChoose a denomination:",
            reply_markup=value_keyboard(values),
        )
    except Exception as e:
        logger.error(f"App callback error: {e}")
        await query.edit_message_text("Selection error. Please use /buy to restart.")


async def value_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()

    try:
        catalog = load_catalog()
        category = context.user_data.get("category")
        app_name = context.user_data.get("app")
        app_info = catalog[category][app_name]
        values = app_info.get("values", []) if isinstance(app_info, dict) else app_info
        index = int(query.data.split(":", 1)[1])

        context.user_data["value"] = str(values[index])
        context.user_data["screen"] = "confirmation"

        await query.edit_message_text(
            "Please review your selection:\n\n"
            f"Category: {category}\n"
            f"App: {app_name}\n"
            f"Value: ₹{values[index]}\n\n"
            "Press Confirm to proceed to checkout.",
            reply_markup=confirmation_keyboard(),
        )
    except Exception:
        await query.edit_message_text("Selection error. Please use /buy to restart.")


async def back_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()
    destination = query.data.split(":", 1)[1]

    try:
        catalog = load_catalog()
        category = context.user_data.get("category")

        if destination == "categories":
            await query.edit_message_text("Choose a category:", reply_markup=category_keyboard(catalog))
            context.user_data["screen"] = "categories"
        elif destination == "apps":
            await query.edit_message_text(f"Category: {category}\n\nChoose an app:", reply_markup=app_keyboard(catalog[category]))
            context.user_data["screen"] = "apps"
        elif destination == "values":
            app_name = context.user_data.get("app")
            app_info = catalog[category][app_name]
            values = app_info.get("values", []) if isinstance(app_info, dict) else app_info
            await query.edit_message_text(f"App: {app_name}\n\nChoose a denomination:", reply_markup=value_keyboard(values))
            context.user_data["screen"] = "values"
    except Exception:
        await query.edit_message_text("Your selection expired. Please use /buy again.")


async def cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()
    context.user_data.clear()
    await query.edit_message_text("Selection cleared.")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    config = context.application.bot_data["config"]
    mode = "TEST MODE" if config.dry_run else "LIVE MODE"
    await update.effective_message.reply_text(f"Bot is running.\nMode: {mode}")


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    context.user_data.clear()
    await update.effective_message.reply_text("Selection cleared.")


async def inspect_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    message = await update.effective_message.reply_text("🔎 Rooter website inspect ho rahi hai...")
    try:
        result = await inspect_rooter()
        lines = [f"Rooter inspection complete\nHTTP status: {result['status']}\nVisible controls:"]
        for item in result["controls"][:30]:
            label = item["text"] or item["placeholder"] or item["ariaLabel"]
            if label: lines.append(f"- {item['tag']}: {label}")
        await message.edit_text("\n".join(lines)[:4000])
    except Exception:
        await message.edit_text("Inspection failed. Check logs.")


async def product_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    message = update.effective_message
    if not context.args:
        await message.reply_text("Usage:\n/product https://shop.rooter.gg/product/bgmi-uc-purchase")
        return

    product_url = " ".join(context.args).strip()
    status_message = await message.reply_text("🔎 Product inspect ho raha hai...")

    try:
        result = await inspect_product(product_url)
        lines = [
            f"Product: {result['title']}", f"URL: {result['url']}", "",
            f"Stock: {result['stock_status']}", "", "OPTIONS / PRICE LABELS:"
        ]
        
        for option in result["options"][:45]:
            disabled = " [DISABLED]" if option["disabled"] else ""
            prices = ", ".join(f"₹{price}" for price in option["prices_found"])
            lines.append(f"- {option['label']}{disabled} | Stock: {option.get('stock_status', 'UNKNOWN')}")

        lines.extend(["", "WALLET:", f"Balance-labelled amount: ₹{result['wallet_balance']}" if result["wallet_balance"] is not None else "Balance not detected."])
        
        output = "\n".join(lines)
        for start in range(0, len(output), 3900):
            chunk = output[start:start + 3900]
            if start == 0: await status_message.edit_text(chunk)
            else: await message.reply_text(chunk)
    except Exception:
        await status_message.edit_text("Product inspection failed.")


async def login_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return

    if not context.args:
        await update.effective_message.reply_text("Usage: /login 9876543210")
        return

    mobile_number = "".join(context.args).strip()
    if not mobile_number.isdigit() or len(mobile_number) < 10:
        await update.effective_message.reply_text("Please enter a valid mobile number.")
        return

    await update.effective_message.reply_text(f"⚙️ Starting login process for {mobile_number} in background...")

    context.application.bot_data["otp_future"] = asyncio.Future()
    storage_path = os.getenv("ROOTER_STORAGE_STATE_PATH", "session_state.json").strip()
    chat_id = update.effective_chat.id

    async def status_callback(text, photo_path=None):
        try:
            if photo_path and os.path.exists(photo_path):
                with open(photo_path, 'rb') as photo:
                    await context.bot.send_photo(chat_id=chat_id, photo=photo, caption=text)
            else:
                await context.bot.send_message(chat_id=chat_id, text=text)
        except Exception as e:
            logger.error(f"Failed to send status update: {e}")

    async def task_wrapper():
        try:
            await perform_login(mobile_number, context.application.bot_data["otp_future"], storage_path, status_callback)
        except Exception as e:
            logger.exception("Background task crashed silently!")
            await status_callback(f"❌ Code Error (Syntax/Crash): {str(e)}")

    asyncio.create_task(task_wrapper())


async def otp_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return

    if not context.args:
        await update.effective_message.reply_text("Usage: /otp 123456")
        return

    otp_code = "".join(context.args).strip()
    otp_future = context.application.bot_data.get("otp_future")

    if not otp_future or otp_future.done():
        await update.effective_message.reply_text("Koi active login process nahi chal raha. Pehle /login command use karein.")
        return

    otp_future.set_result(otp_code)
    await update.effective_message.reply_text("✅ OTP browser me bhej diya gaya hai. Wait kijiye...")


async def logout_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return
    
    storage_path = os.getenv("ROOTER_STORAGE_STATE_PATH", "session_state.json").strip()
    
    try:
        if os.path.exists(storage_path):
            os.remove(storage_path)
            await update.effective_message.reply_text("🔓 **Logged out successfully!** Purana session delete ho gaya hai. Ab aap naye number se /login kar sakte hain.")
        else:
            await update.effective_message.reply_text("⚠️ Koi active session file nahi mili. Aap already logged out hain.")
    except Exception as e:
        await update.effective_message.reply_text(f"❌ Logout karne mein error aaya: {str(e)}")


async def confirm_purchase(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await authorized(update, context):
        return
    await query.answer()

    app_name = context.user_data.get('app')
    target_value = context.user_data.get('value')
    keyword = context.user_data.get('keyword', app_name.lower().replace(" ", "-") if app_name else "")
    
    if not app_name or not target_value:
        await query.edit_message_text("Selection expired. Use /buy to start again.")
        return

    await query.edit_message_text(f"🚀 Initiating LIVE purchase for {app_name} (₹{target_value})...")
    
    product_url = f"https://shop.rooter.gg/product/{keyword}"
    storage_path = os.getenv("ROOTER_STORAGE_STATE_PATH", "session_state.json").strip()
    chat_id = update.effective_chat.id

    context.user_data["purchase_future"] = asyncio.Future()

    async def status_callback(text, photo_path=None, ask_confirmation=False):
        try:
            reply_markup = None
            if ask_confirmation:
                reply_markup = InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ Confirm & Pay Now", callback_data="buy_final:yes")],
                    [InlineKeyboardButton("❌ Cancel Purchase", callback_data="buy_final:no")]
                ])

            if photo_path and os.path.exists(photo_path):
                with open(photo_path, 'rb') as photo:
                    await context.bot.send_photo(chat_id=chat_id, photo=photo, caption=text, reply_markup=reply_markup, parse_mode="Markdown")
            else:
                await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup, parse_mode="Markdown")
        except Exception as e:
            logger.error(f"Status update error: {e}")

    async def task_wrapper():
        try:
            await purchase_product(product_url, target_value, storage_path, status_callback, context.user_data["purchase_future"])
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
            await query.edit_message_caption(caption="✅ **Payment Confirmed!** Proceeding with purchase...")
        except:
            await query.edit_message_text(text="✅ **Payment Confirmed!** Proceeding with purchase...")
    else:
        future.set_result(False)
        await query.answer("Payment cancelled.")
        try:
            await query.edit_message_caption(caption="❌ **Payment Cancelled!** Aborting purchase.")
        except:
            await query.edit_message_text(text="❌ **Payment Cancelled!** Aborting purchase.")


def main():
    config = load_config()
    load_catalog()

    app = Application.builder().token(config.telegram_bot_token).build()
    app.bot_data["config"] = config

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("buy", buy))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CommandHandler("inspect", inspect_command))
    app.add_handler(CommandHandler("product", product_command))
    app.add_handler(CommandHandler("login", login_command))
    app.add_handler(CommandHandler("otp", otp_command))
    app.add_handler(CommandHandler("logout", logout_command))

    app.add_handler(CallbackQueryHandler(category_callback, pattern=r"^cat:"))
    app.add_handler(CallbackQueryHandler(app_callback, pattern=r"^app:"))
    app.add_handler(CallbackQueryHandler(value_callback, pattern=r"^val:"))
    app.add_handler(CallbackQueryHandler(back_callback, pattern=r"^back:"))
    app.add_handler(CallbackQueryHandler(confirm_purchase, pattern=r"^confirm:buy$"))
    app.add_handler(CallbackQueryHandler(cancel_callback, pattern=r"^cancel$"))
    app.add_handler(CallbackQueryHandler(final_buy_callback, pattern=r"^buy_final:"))

    logger.info("Starting Rooter Gift Card Bot")
    app.run_polling()


if __name__ == "__main__":
    main()
