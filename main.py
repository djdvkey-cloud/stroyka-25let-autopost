"""Entry point for 'Редакция | 25 лет стройки' v0.1."""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand

from editorial.bot import (
    AiogramTelegramSender,
    build_editorial_router,
    scheduler_loop,
    verify_distinct_channels_via_telegram,
)
from editorial.budget import BudgetGuard
from editorial.config import EditorialConfig
from editorial.db import EditorialDB
from editorial.memory import EditorialMemory
from editorial.providers import GeminiImageProvider, OpenAIProviders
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
        imported = memory.import_archive_snapshot(
            config.archive_seed_path, channel_id=config.channel_id
        )
        logger.info("Archive seed checked (%s): %d posts synced", config.archive_seed_path, imported)

    budget = BudgetGuard(db, config)
    providers = OpenAIProviders(config)
    gemini_images = GeminiImageProvider(config)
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
        gemini_image_provider=gemini_images,
    )

    bot = Bot(token=config.bot_token)
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="assistant", description="🎙 Личный помощник (голос, фото, PDF)"),
                BotCommand(command="studio", description="🎨 Студия картинок (открытки, дом, аватарки)"),
                BotCommand(command="memory", description="🧠 Личная память помощника"),
                BotCommand(command="new", description="🧹 Начать новый диалог"),
                BotCommand(command="editorial", description="📢 Редакция «25 лет стройки»"),
                BotCommand(command="menu", description="📋 Меню текущего режима"),
                BotCommand(command="budget", description="💰 Расходы API и модели"),
            ]
        )
    except Exception:
        logger.exception("Failed to register bot commands")
    if config.test_channel_id:
        await verify_distinct_channels_via_telegram(bot, config)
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

    # R10: Explicit startup warnings to owner (interrupted ops or missing profile)
    startup_warnings: list[str] = []
    if any(recovery.values()):
        startup_warnings.append(
            f"⚠️ Восстановление после перезапуска: {recovery}\n"
            "Незавершённые платные операции и публикации автоматически НЕ повторялись."
        )
    if not memory.profile_loaded_from_file:
        startup_warnings.append(
            f"⚠️ Файл редакционного профиля {config.profile_path} не найден — "
            "используются базовые правила по умолчанию."
        )
    if startup_warnings:
        try:
            await bot.send_message(config.owner_tg_id, "\n\n".join(startup_warnings))
        except Exception:
            logger.exception("Failed to send startup warning to owner")

    sched_task = asyncio.create_task(scheduler_loop(config, publisher, bot))
    try:
        logger.info(
            "Starting editorial bot v0.1 (channel=%s, allow_main=%s, tz=%s, db=%s, journal=%s)",
            config.channel_id,
            config.allow_main_channel_publish,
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
