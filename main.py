"""Entry point for 'Редакция | 25 лет стройки' v0.1."""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher

from editorial.bot import AiogramTelegramSender, build_editorial_router, scheduler_loop
from editorial.budget import BudgetGuard
from editorial.config import EditorialConfig
from editorial.db import EditorialDB
from editorial.memory import EditorialMemory
from editorial.providers import OpenAIProviders
from editorial.publisher import ChannelPublisher
from editorial.workflow import EditorialService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("editorial.main")


async def run() -> None:
    config = EditorialConfig.from_env()
    if not config.bot_token:
        raise RuntimeError("BOT_TOKEN is required")
    if config.owner_tg_id <= 0:
        raise RuntimeError("OWNER_TG_ID must be a positive Telegram user ID")

    config.ensure_dirs()
    db = EditorialDB(config.db_path)

    # Safe startup recovery before starting polling or scheduler
    recovery = db.recover_interrupted_state()
    if any(recovery.values()):
        logger.warning("Startup recovery report: %s", recovery)

    memory = EditorialMemory(db, config.profile_path)
    if config.archive_seed_path and config.archive_seed_path.is_file():
        imported = memory.import_archive_snapshot(config.archive_seed_path)
        logger.info("Archive seed checked (%s): %d posts synced", config.archive_seed_path, imported)

    budget = BudgetGuard(db, config)
    providers = OpenAIProviders(config)
    service = EditorialService(
        config=config,
        db=db,
        memory=memory,
        budget=budget,
        text_provider=providers,
        image_provider=providers,
        vision_provider=providers,
        speech_provider=providers,
        search_provider=providers,
    )

    bot = Bot(token=config.bot_token)
    publisher = ChannelPublisher(config, db, AiogramTelegramSender(bot))

    dp = Dispatcher()
    dp.include_router(
        build_editorial_router(
            config=config,
            db=db,
            memory=memory,
            budget=budget,
            service=service,
            publisher=publisher,
            providers=providers,
            bot=bot,
        )
    )

    if any(recovery.values()):
        try:
            await bot.send_message(
                config.owner_tg_id,
                f"⚠️ Восстановление после перезапуска: {recovery}\n"
                "Незавершённые платные операции и публикации автоматически НЕ повторялись.",
            )
        except Exception:
            logger.exception("Failed to send recovery alert to owner")

    sched_task = asyncio.create_task(scheduler_loop(config, publisher, bot))
    try:
        logger.info(
            "Starting editorial bot v0.1 (channel=%s, tz=%s, db=%s, journal=%s)",
            config.channel_id,
            config.timezone_name,
            config.db_path,
            db.get_journal_mode(),
        )
        await dp.start_polling(
            bot,
            allowed_updates=["message", "callback_query", "message_reaction_count"],
        )
    finally:
        sched_task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(run())
