import asyncio
import logging

import uvicorn

from monitor_bot.api_server import create_api_app
from monitor_bot.core.runtime import get_runtime

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


async def run_unified_service():
    rt = get_runtime()
    await rt.start()

    tg_app = None
    if rt.config.enable_telegram_bot:
        from monitor_bot.main import build_telegram_application, setup_bot_commands

        tg_app = build_telegram_application(rt)
        await tg_app.initialize()
        await tg_app.start()
        await setup_bot_commands(tg_app)
        await tg_app.updater.start_polling(drop_pending_updates=True)
        logger.info("Optional Telegram Admin Bot polling started")
    else:
        logger.info("Running in pure Headless Website + Admin Panel API mode (Telegram disabled)")

    api_app = create_api_app(rt)
    uv_config = uvicorn.Config(
        app=api_app,
        host=rt.config.api_host,
        port=rt.config.api_port,
        log_level="info",
    )
    server = uvicorn.Server(uv_config)
    logger.info(
        "FastAPI Website Fulfillment API V3 listening on %s:%s",
        rt.config.api_host,
        rt.config.api_port,
    )

    try:
        await server.serve()
    finally:
        logger.info("Shutting down Fulfillment V3 service...")
        if tg_app is not None:
            try:
                await tg_app.updater.stop()
                await tg_app.stop()
                await tg_app.shutdown()
            except Exception as e:
                logger.warning("Telegram shutdown warning: %s", e)
        await rt.stop()


def main():
    asyncio.run(run_unified_service())


if __name__ == "__main__":
    main()
