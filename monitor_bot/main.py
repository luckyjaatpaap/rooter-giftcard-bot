
import logging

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

CATEGORIES = {
    "gaming": "🎮 Gaming",
    "shopping": "🛍 Shopping",
    "food": "🍔 Food & Dining",
    "entertainment": "🎬 Entertainment",
    "other": "🎁 Other",
}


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


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return

    await update.effective_message.reply_text(
        "🎁 Rooter Gift Card Bot\\n\\n"
        "Commands:\\n"
        "/buy - Choose a gift card\\n"
        "/status - Check bot status\\n"
        "/cancel - Clear selection\\n"
        "/help - Help\\n\\n"
        "Purchase automation is not enabled yet."
    )


async def buy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return

    keyboard = [
        [InlineKeyboardButton(label, callback_data=f"cat:{key}")]
        for key, label in CATEGORIES.items()
    ]

    await update.effective_message.reply_text(
        "Choose a gift card category:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def category_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    if not await authorized(update, context):
        return

    await query.answer()
    key = query.data.split(":", 1)[1]

    if key not in CATEGORIES:
        await query.edit_message_text("Invalid category. Use /buy again.")
        return

    context.user_data["category"] = key

    await query.edit_message_text(
        f"Selected: {CATEGORIES[key]}\\n\\n"
        "Product selection will be added in the next step."
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return

    config = context.application.bot_data["config"]
    mode = "TEST MODE" if config.dry_run else "LIVE MODE"

    await update.effective_message.reply_text(
        f"Bot is running.\\nMode: {mode}\\n"
        "Rooter checkout is not connected yet."
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return

    context.user_data.clear()
    await update.effective_message.reply_text(
        "Selection cleared. No purchase was made."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update, context):
        return

    await update.effective_message.reply_text(
        "/start - Welcome\\n"
        "/buy - Choose category\\n"
        "/status - Bot status\\n"
        "/cancel - Clear selection\\n"
        "/help - Show commands"
    )


def main():
    config = load_config()
    app = Application.builder().token(config.telegram_bot_token).build()
    app.bot_data["config"] = config

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("buy", buy))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CallbackQueryHandler(category_callback, pattern=r"^cat:"))

    logger.info("Starting Rooter Gift Card Bot")
    app.run_polling()


if __name__ == "__main__":
    main()
