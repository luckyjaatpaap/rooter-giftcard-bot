import json
import logging
from monitor_bot.rooter_client import inspect_rooter
from monitor_bot.rooter_client import inspect_product
from pathlib import Path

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
    rows = [
        [button(name, f"app:{index}")]
        for index, name in enumerate(apps.keys())
    ]
    rows.append([button("⬅️ Back to categories", "back:categories")])
    return InlineKeyboardMarkup(rows)


def value_keyboard(values):
    rows = [
        [button(f"₹{value}", f"val:{index}")]
        for index, value in enumerate(values)
    ]
    rows.append([button("⬅️ Back to apps", "back:apps")])
    return InlineKeyboardMarkup(rows)


def confirmation_keyboard():
    return InlineKeyboardMarkup([
        [button("✅ Confirm selection (test only)", "confirm:test")],
        [button("⬅️ Back to values", "back:values")],
        [button("❌ Cancel", "cancel")],
    ])


async def authorized(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = context.application.bot_data["config"]
    user = update.effective_user
    chat = update.effective_chat

    if (
        user is None
        or chat is None
        or user.id != config.allowed_user_id
        or chat.type != "private"
    ):
        if update.callback_query:
            await update.callback_query.answer(
                "Access denied.", show_alert=True
            )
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
        "Use /buy to browse gift cards.\n"
        "Use /status to check bot status."
    )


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

        if index < 0 or index >= len(categories):
            raise ValueError("Invalid category index")

        category = categories[index]
        apps = catalog[category]

        if not isinstance(apps, dict):
            raise ValueError("Invalid category catalog")

        context.user_data["category"] = category
        context.user_data["screen"] = "apps"

        await query.edit_message_text(
            f"Category: {category}\n\nChoose an app:",
            reply_markup=app_keyboard(apps),
        )
    except (ValueError, IndexError, OSError, json.JSONDecodeError):
        await query.edit_message_text(
            "Catalog error. Please try /buy again."
        )
        logger.exception("Could not display category")


async def app_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if not await authorized(update, context):
        return

    await query.answer()

    try:
        catalog = load_catalog()
        category = context.user_data.get("category")

        if category not in catalog:
            raise ValueError("Category not selected")

        apps = catalog[category]
        names = list(apps.keys())
        index = int(query.data.split(":", 1)[1])

        if index < 0 or index >= len(names):
            raise ValueError("Invalid app index")

        app_name = names[index]
        app_info = apps[app_name]
        values = app_info.get("values", [])

        if not isinstance(values, list):
            raise ValueError("Invalid denomination list")

        context.user_data["app"] = app_name
        context.user_data["keyword"] = app_info.get("keyword", app_name)
        context.user_data["screen"] = "values"

        if not values:
            await query.edit_message_text(
                f"App: {app_name}\n\n"
                "No denominations have been configured for this app yet.",
                reply_markup=InlineKeyboardMarkup([
                    [button("⬅️ Back to apps", "back:apps")],
                    [button("🏠 Categories", "back:categories")],
                ]),
            )
            return

        await query.edit_message_text(
            f"App: {app_name}\n\nChoose a denomination:",
            reply_markup=value_keyboard(values),
        )
    except (ValueError, IndexError, OSError, json.JSONDecodeError):
        await query.edit_message_text(
            "Selection error. Please use /buy to restart."
        )
        logger.exception("Could not display app")


async def value_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if not await authorized(update, context):
        return

    await query.answer()

    try:
        catalog = load_catalog()
        category = context.user_data.get("category")
        app_name = context.user_data.get("app")

        if category not in catalog or app_name not in catalog[category]:
            raise ValueError("Selection missing")

        values = catalog[category][app_name].get("values", [])
        index = int(query.data.split(":", 1)[1])

        if index < 0 or index >= len(values):
            raise ValueError("Invalid denomination")

        context.user_data["value"] = str(values[index])
        context.user_data["screen"] = "confirmation"

        await query.edit_message_text(
            "Please review your selection:\n\n"
            f"Category: {category}\n"
            f"App: {app_name}\n"
            f"Value: ₹{values[index]}\n\n"
            "This is a test confirmation only. No purchase will be made.",
            reply_markup=confirmation_keyboard(),
        )
    except (ValueError, IndexError, OSError, json.JSONDecodeError):
        await query.edit_message_text(
            "Selection error. Please use /buy to restart."
        )
        logger.exception("Could not select denomination")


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
            await query.edit_message_text(
                "Choose a category:",
                reply_markup=category_keyboard(catalog),
            )
            context.user_data.clear()
            context.user_data["screen"] = "categories"

        elif destination == "apps":
            if category not in catalog:
                raise ValueError("Category missing")

            context.user_data.pop("app", None)
            context.user_data.pop("value", None)
            context.user_data["screen"] = "apps"

            await query.edit_message_text(
                f"Category: {category}\n\nChoose an app:",
                reply_markup=app_keyboard(catalog[category]),
            )

        elif destination == "values":
            if category not in catalog:
                raise ValueError("Category missing")

            app_name = context.user_data.get("app")
            if app_name not in catalog[category]:
                raise ValueError("App missing")

            values = catalog[category][app_name].get("values", [])
            if not values:
                await query.edit_message_text(
                    "No denominations configured.",
                    reply_markup=InlineKeyboardMarkup([
                        [button("⬅️ Back to apps", "back:apps")]
                    ]),
                )
                return

            context.user_data.pop("value", None)
            context.user_data["screen"] = "values"

            await query.edit_message_text(
                f"App: {app_name}\n\nChoose a denomination:",
                reply_markup=value_keyboard(values),
            )

    except (ValueError, OSError, json.JSONDecodeError):
        await query.edit_message_text(
            "Your selection expired. Please use /buy again."
        )


async def confirm_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if not await authorized(update, context):
        return

    await query.answer()

    if context.user_data.get("screen") != "confirmation":
        await query.edit_message_text(
            "Selection expired. Use /buy to start again."
        )
        return

    await query.edit_message_text(
        "✅ Test selection received.\n\n"
        f"App: {context.user_data.get('app')}\n"
        f"Value: ₹{context.user_data.get('value')}\n\n"
        "No payment or purchase was made.\n"
        "Rooter checkout integration is the next step."
    )


async def cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if not await authorized(update, context):
        return

    await query.answer()
    context.user_data.clear()
    await query.edit_message_text(
        "Selection cleared. No purchase was made. Use /buy to start again."
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return

    config = context.application.bot_data["config"]
    mode = "TEST MODE" if config.dry_run else "LIVE MODE"

    await update.effective_message.reply_text(
        f"Bot is running.\nMode: {mode}\n"
        "Rooter checkout is not connected yet."
    )


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return

    context.user_data.clear()
    await update.effective_message.reply_text(
        "Selection cleared. No purchase was made."
    )


async def inspect_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if not await authorized(update, context):
        return

    message = await update.effective_message.reply_text(
        "🔎 Rooter website inspect ho rahi hai..."
    )

    try:
        result = await inspect_rooter()

        lines = [
            "Rooter inspection complete",
            f"HTTP status: {result['status']}",
            f"Page title: {result['title']}",
            f"URL: {result['url']}",
            "",
            "Visible controls:",
        ]

        for item in result["controls"][:30]:
            label = item["text"] or item["placeholder"] or item["ariaLabel"]
            if label:
                lines.append(f"- {item['tag']}: {label}")

        output = "\n".join(lines)

        # Telegram message limit protection
        await message.edit_text(output[:4000])

    except Exception:
        logger.exception("Rooter inspection failed")
        await message.edit_text(
            "Inspection failed. Railway deployment logs check karo."
        )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return

    await update.effective_message.reply_text(
        "/start - Welcome\n"
        "/buy - Choose category, app and value\n"
        "/status - Bot status\n"
        "/cancel - Clear selection\n"
        "/help - Show commands"
    )


async def product_command(update, context):
    if not await authorized(update, context):
        return

    message = update.effective_message

    if not context.args:
        await message.reply_text(
            "Usage:\n"
            "/product https://shop.rooter.gg/product/bgmi-uc-purchase"
        )
        return

    product_url = " ".join(context.args).strip()
    status_message = await message.reply_text(
        "🔎 Product inspect ho raha hai..."
    )

    try:
        result = await inspect_product(product_url)

        lines = [
            f"Product: {result['title']}",
            f"HTTP: {result['status']}",
            f"URL: {result['url']}",
            "",
            f"Stock: {result['stock_status']}",
            f"Evidence: {result['stock_reason']}",
            "",
            "OPTIONS / PRICE LABELS:",
        ]

        # BUG FIXED HERE: lines.append() is now properly indented inside the loop!
        for option in result["options"][:45]:
            disabled = " [DISABLED]" if option["disabled"] else ""
            prices = ", ".join(
                f"₹{price}" for price in option["prices_found"]
            )
            stock = option.get("stock_status", "UNKNOWN")

            lines.append(
                f"- {option['label']}{disabled}"
                + (f" | amounts found: {prices}" if prices else "")
                + f" | Stock: {stock}"
            )

        lines.extend([
            "",
            "WALLET:",
            (
                f"Balance-labelled amount: ₹{result['wallet_balance']}"
                if result["wallet_balance"] is not None
                else "Balance not detected."
            ),
            result["wallet_note"],
            "",
            "Note: prices are not yet reliably classified as "
            "listed price vs payable price.",
        ])

        output = "\n".join(lines)

        # Telegram messages have a length limit.
        for start in range(0, len(output), 3900):
            chunk = output[start:start + 3900]
            if start == 0:
                await status_message.edit_text(chunk)
            else:
                await message.reply_text(chunk)

    except Exception:
        logger.exception("Product inspection failed")
        await status_message.edit_text(
            "Product inspection failed. Railway deployment logs check karo."
        )


def main():
    config = load_config()
    load_catalog()

    app = Application.builder().token(config.telegram_bot_token).build()
    app.bot_data["config"] = config

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("buy", buy))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("inspect", inspect_command))
    app.add_handler(CommandHandler("product", product_command))
    app.add_handler(CallbackQueryHandler(category_callback, pattern=r"^cat:"))
    app.add_handler(CallbackQueryHandler(app_callback, pattern=r"^app:"))
    app.add_handler(CallbackQueryHandler(value_callback, pattern=r"^val:"))
    app.add_handler(CallbackQueryHandler(back_callback, pattern=r"^back:"))
    app.add_handler(CallbackQueryHandler(confirm_test, pattern=r"^confirm:test$"))
    app.add_handler(CallbackQueryHandler(cancel_callback, pattern=r"^cancel$"))

    logger.info("Starting Rooter Gift Card Bot")
    app.run_polling()


if __name__ == "__main__":
    main()
