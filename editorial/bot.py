"""Telegram Bot interface (aiogram 3) for 'Редакция | 25 лет стройки' v0.1."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
import uuid

from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
)

from .budget import BudgetExceededError, BudgetGuard
from .config import EditorialConfig
from .db import EditorialDB
from .memory import EditorialMemory
from .models import (
    DeliveryMode,
    MediaRecord,
    MemoryScope,
    PostRecord,
    PostStatus,
    PostVersionRecord,
    TELEGRAM_MESSAGE_LIMIT,
    classify_delivery_mode,
)
from .providers import OpenAIProviders
from .publisher import ChannelPublisher, TelegramSender
from .workflow import (
    ContentTooLongError,
    EditorialService,
    OperationBusyError,
    PermissionDeniedError,
)

logger = logging.getLogger("editorial.bot")


class AiogramTelegramSender(TelegramSender):
    """Concrete TelegramSender backed by aiogram 3 Bot."""

    def __init__(self, bot: Bot):
        self.bot = bot

    @staticmethod
    def _input_file(media: MediaRecord) -> str | FSInputFile:
        if media.telegram_file_id:
            return media.telegram_file_id
        return FSInputFile(media.file_path)

    async def send_text(self, chat_id: str, text: str) -> int:
        msg = await self.bot.send_message(chat_id=chat_id, text=text)
        return int(msg.message_id)

    async def send_photo(
        self, chat_id: str, media: MediaRecord, caption: str | None = None
    ) -> int:
        msg = await self.bot.send_photo(
            chat_id=chat_id, photo=self._input_file(media), caption=caption
        )
        return int(msg.message_id)

    async def send_video(
        self, chat_id: str, media: MediaRecord, caption: str | None = None
    ) -> int:
        msg = await self.bot.send_video(
            chat_id=chat_id, video=self._input_file(media), caption=caption
        )
        return int(msg.message_id)

    async def send_media_group(
        self, chat_id: str, media_items: list[MediaRecord], caption: str | None = None
    ) -> list[int]:
        group: list[InputMediaPhoto | InputMediaVideo] = []
        for idx, m in enumerate(media_items):
            cap = caption if idx == 0 else None
            if m.media_type == "video":
                group.append(InputMediaVideo(media=self._input_file(m), caption=cap))
            else:
                group.append(InputMediaPhoto(media=self._input_file(m), caption=cap))
        msgs = await self.bot.send_media_group(chat_id=chat_id, media=group)
        return [int(m.message_id) for m in msgs]


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🤖 Автономный пост", callback_data="ed:new_auto"),
                InlineKeyboardButton(text="💡 Вердикт (15 сек)", callback_data="ed:new_verdict"),
            ],
            [
                InlineKeyboardButton(text="✍️ Своя мысль / медиа", callback_data="ed:new_init"),
                InlineKeyboardButton(text="📋 Очередь и статусы", callback_data="ed:queue"),
            ],
            [
                InlineKeyboardButton(text="💰 Бюджет и модели", callback_data="ed:budget"),
                InlineKeyboardButton(text="💾 Экспорт памяти", callback_data="ed:export"),
            ],
        ]
    )


def post_card_keyboard(
    post: PostRecord, version: PostVersionRecord, has_test_channel: bool
) -> InlineKeyboardMarkup:
    pid = post.id
    vid = version.id
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="✅ В расписание", callback_data=f"ed:approve:{pid}:{vid}"),
            InlineKeyboardButton(text="🚀 Сейчас в канал", callback_data=f"ed:pubnow:{pid}:{vid}"),
        ],
    ]
    if has_test_channel:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🧪 Проверка в тест-канале", callback_data=f"ed:pubtest:{pid}:{vid}"
                )
            ]
        )
    rows.extend(
        [
            [
                InlineKeyboardButton(text="🎤 Правка", callback_data=f"ed:revise:{pid}:{vid}"),
                InlineKeyboardButton(text="🖼 Фото OpenAI", callback_data=f"ed:img:{pid}:{vid}:std"),
                InlineKeyboardButton(text="✨ HQ фото", callback_data=f"ed:img:{pid}:{vid}:hq"),
            ],
            [
                InlineKeyboardButton(
                    text="🍌 Промпт Nano Banana", callback_data=f"ed:ext:{pid}:{vid}:nano_banana"
                ),
                InlineKeyboardButton(
                    text="🎬 Сценарий Flow", callback_data=f"ed:ext:{pid}:{vid}:google_flow"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📎 Загрузить свои медиа", callback_data=f"ed:media:{pid}:{vid}"
                ),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"ed:reject:{pid}:{vid}"),
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_editorial_router(
    *,
    config: EditorialConfig,
    db: EditorialDB,
    memory: EditorialMemory,
    budget: BudgetGuard,
    service: EditorialService,
    publisher: ChannelPublisher,
    providers: OpenAIProviders,
    bot: Bot,
) -> Router:
    router = Router()
    # Lightweight ephemeral input mode per owner chat: (action, post_id)
    pending_input: dict[int, tuple[str, int | None]] = {}
    background_tasks: set[asyncio.Task[Any]] = set()

    def is_owner(user_id: int | None) -> bool:
        return user_id is not None and config.owner_tg_id > 0 and user_id == config.owner_tg_id

    def spawn(coro: Any) -> None:
        task = asyncio.create_task(coro)
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)

    async def send_post_preview(chat_id: int, post: PostRecord, version: PostVersionRecord) -> None:
        """Render preview matching the actual channel delivery format 1-to-1."""
        media_items = db.get_media_ordered(version.media_ids)
        mode = classify_delivery_mode(version.text, [m.media_type for m in media_items])
        summary = budget.get_summary(post_id=post.id)

        header = (
            f"🏗 ИИ-редакция | Пост #{post.id} (v{version.version_no})\n"
            f"Статус: {post.status} · Режим: {post.mode}\n"
            f"Длина: {len(version.text)} симв. · Формат: {mode.value}\n"
            f"Бюджет поста: ${summary.get('post_spend_usd', 0.0):.2f} · "
            f"Месяц: ${summary['monthly_spend_usd']:.2f}/${summary['monthly_limit_usd']:.2f}"
        )
        if post.scheduled_at:
            header += f"\n📅 Слот: {post.scheduled_at}"
        if mode == DeliveryMode.TOO_LONG:
            header += (
                f"\n⚠️ Текст превышает {TELEGRAM_MESSAGE_LIMIT} симв. — перед утверждением "
                "нужно сократить или разделить на 2 поста."
            )

        sender = AiogramTelegramSender(bot)
        if mode == DeliveryMode.TEXT_ONLY:
            await bot.send_message(chat_id, version.text)
        elif mode == DeliveryMode.SINGLE_PHOTO_CAPTION:
            await sender.send_photo(str(chat_id), media_items[0], caption=version.text)
        elif mode == DeliveryMode.SINGLE_VIDEO_CAPTION:
            await sender.send_video(str(chat_id), media_items[0], caption=version.text)
        elif mode == DeliveryMode.MEDIA_GROUP_CAPTION:
            await sender.send_media_group(str(chat_id), media_items, caption=version.text)
        elif mode == DeliveryMode.MEDIA_THEN_TEXT:
            if len(media_items) == 1:
                if media_items[0].media_type == "video":
                    await sender.send_video(str(chat_id), media_items[0], caption=None)
                else:
                    await sender.send_photo(str(chat_id), media_items[0], caption=None)
            else:
                await sender.send_media_group(str(chat_id), media_items, caption=None)
            await bot.send_message(chat_id, version.text)
        else:
            await bot.send_message(chat_id, version.text[:4000] + "\n…[обрезано в превью]")

        await bot.send_message(
            chat_id,
            header,
            reply_markup=post_card_keyboard(post, version, has_test_channel=bool(config.test_channel_id)),
        )

    @router.message(Command("start", "menu"))
    async def cmd_menu(message: types.Message) -> None:
        if not is_owner(message.from_user.id if message.from_user else None):
            await message.answer("Доступ разрешён только владельцу канала.")
            return
        summary = budget.get_summary()
        await message.answer(
            "🏗 Редакция «25 лет стройки» (v0.1)\n"
            f"Канал: {config.channel_id}\n"
            f"Бюджет месяца: ${summary['monthly_spend_usd']:.2f} / ${summary['monthly_limit_usd']:.2f}",
            reply_markup=main_menu_keyboard(),
        )

    @router.callback_query(F.data.startswith("ed:"))
    async def on_callback(query: types.CallbackQuery) -> None:
        uid = query.from_user.id if query.from_user else None
        if not is_owner(uid):
            await query.answer("Доступ только для владельца канала.", show_alert=True)
            return
        assert uid is not None
        chat_id = query.message.chat.id if query.message else uid
        parts = (query.data or "").split(":")
        action = parts[1] if len(parts) > 1 else ""

        if action == "queue":
            await query.answer()
            posts = db.list_posts(limit=10)
            if not posts:
                await bot.send_message(chat_id, "Очередь пуста.", reply_markup=main_menu_keyboard())
                return
            lines = ["📋 Последние материалы:"]
            for p in posts:
                slot = f" | 📅 {p.scheduled_at}" if p.scheduled_at else ""
                lines.append(f"• #{p.id} [{p.status}] {p.topic[:55]}{slot}")
            await bot.send_message(chat_id, "\n".join(lines), reply_markup=main_menu_keyboard())
            return

        if action == "budget":
            await query.answer()
            s = budget.get_summary()
            await bot.send_message(
                chat_id,
                "💰 Бюджет и модели (v0.1)\n"
                f"Расход за месяц: ${s['monthly_spend_usd']:.2f} / ${s['monthly_limit_usd']:.2f}\n"
                f"Порог предупреждения: ${s['warn_threshold_usd']:.2f}\n"
                f"Текст/Vision: {config.openai_text_model}\n"
                f"Фото: {config.openai_image_model_default} (HQ: {config.openai_image_model_hq})\n"
                f"Речь: {config.openai_stt_model}",
                reply_markup=main_menu_keyboard(),
            )
            return

        if action == "export":
            await query.answer("Готовлю экспорт…")
            payload = db.export_memory_and_archive()
            raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            await bot.send_document(
                chat_id,
                BufferedInputFile(raw, filename="editorial_memory_archive_export.json"),
                caption="Экспорт редакционной памяти и архива (без секретов).",
            )
            return

        if action == "new_auto":
            await query.answer("Запускаю автономную подготовку…")
            await bot.send_message(chat_id, "🤖 Готовлю автономный материал…")

            async def _job() -> None:
                try:
                    post, ver, warn = await service.create_autonomous_post(uid)
                    await send_post_preview(chat_id, post, ver)
                    if warn:
                        await bot.send_message(chat_id, "⚠️ Расход бюджета превысил порог предупреждения.")
                except (BudgetExceededError, OperationBusyError, Exception) as exc:
                    await bot.send_message(chat_id, f"❌ Не удалось подготовить пост: {exc}")

            spawn(_job())
            return

        if action == "new_verdict":
            await query.answer("Подбираю тему и вопрос…")
            await bot.send_message(chat_id, "💡 Подбираю тему для 15-секундного вердикта…")

            async def _job() -> None:
                try:
                    post, question, _warn = await service.propose_verdict_topic(uid)
                    pending_input[uid] = ("verdict_reply", post.id)
                    kb = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="🤖 Пиши нейтрально без комментария",
                                    callback_data=f"ed:verdict_auto:{post.id}:0",
                                )
                            ]
                        ]
                    )
                    await bot.send_message(
                        chat_id,
                        f"💡 Тема #{post.id}: {post.topic}\n\n"
                        f"Вопрос на 15 секунд:\n{question}\n\n"
                        "Отправьте короткое голосовое или текст в ответ.",
                        reply_markup=kb,
                    )
                except Exception as exc:
                    await bot.send_message(chat_id, f"❌ Ошибка подбора темы: {exc}")

            spawn(_job())
            return

        if action == "new_init":
            await query.answer()
            pending_input[uid] = ("initiative", None)
            await bot.send_message(
                chat_id,
                "✍️ Отправьте голосовое, текст, фото или видео — я соберу черновик поста в стиле канала.",
            )
            return

        # Actions bound to post_id & version_id
        if len(parts) < 4:
            await query.answer("Некорректная кнопка.", show_alert=True)
            return
        post_id = int(parts[2])
        version_id = int(parts[3])

        if action == "verdict_auto":
            await query.answer("Готовлю нейтральный вариант…")

            async def _job() -> None:
                try:
                    post, ver, _warn = await service.complete_verdict_post(uid, post_id, None)
                    await send_post_preview(chat_id, post, ver)
                except Exception as exc:
                    await bot.send_message(chat_id, f"❌ Ошибка: {exc}")

            spawn(_job())
            return

        # Stale-version guard on all version-bound buttons!
        post = db.get_post(post_id)
        if not post or post.active_version_id != version_id:
            await query.answer("Эта версия поста устарела. Используйте кнопки последней версии.", show_alert=True)
            return

        if action == "approve":
            try:
                slot = service.next_publish_slot()
                updated, ver = service.approve_post(
                    uid, post_id, version_id, scheduled_at=slot, target_channel=config.channel_id
                )
                await query.answer("Утверждено и поставлено в расписание!")
                await bot.send_message(
                    chat_id,
                    f"✅ Пост #{updated.id} (v{ver.version_no}) утверждён.\n"
                    f"📅 Выход в {updated.target_channel}: {updated.scheduled_at}",
                )
            except (ContentTooLongError, PermissionDeniedError, ValueError) as exc:
                await query.answer(str(exc)[:180], show_alert=True)
            return

        if action in ("pubnow", "pubtest"):
            target = config.test_channel_id if action == "pubtest" else config.channel_id
            if not target:
                await query.answer("Тестовый канал не настроен.", show_alert=True)
                return
            await query.answer("Запускаю публикацию…")

            async def _pub() -> None:
                try:
                    service.approve_post(
                        uid, post_id, version_id, scheduled_at=None, target_channel=target
                    )
                    outcome = await publisher.publish_approved_post(
                        post_id, expected_version_id=version_id, override_channel=target
                    )
                    if outcome.published:
                        await bot.send_message(
                            chat_id,
                            f"🚀 Опубликовано в {target} (пост #{post_id}, "
                            f"media={outcome.post.published_media_ids}, text={outcome.post.published_text_message_id}).",
                        )
                    elif outcome.duplicate_skipped:
                        await bot.send_message(chat_id, f"ℹ️ Повтор пропущен: {outcome.error or 'уже опубликовано'}")
                    else:
                        await bot.send_message(
                            chat_id,
                            f"⚠️ Статус {outcome.post.status}: {outcome.error}\n"
                            "Автоповтор отключён — проверьте канал вручную.",
                        )
                except Exception as exc:
                    await bot.send_message(chat_id, f"❌ Ошибка публикации: {exc}")

            spawn(_pub())
            return

        if action == "revise":
            await query.answer()
            pending_input[uid] = ("revise", post_id)
            await bot.send_message(
                chat_id,
                f"🎤 Отправьте голосовую или текстовую правку для поста #{post_id}.\n"
                "Подсказка: если нужно закрепить правило навсегда — начните со слов «Запомни на будущее: …».",
            )
            return

        if action == "media":
            await query.answer()
            pending_input[uid] = ("attach_media", post_id)
            await bot.send_message(
                chat_id,
                f"📎 Отправьте фото или видео для поста #{post_id} (предыдущее утверждение будет сброшено).",
            )
            return

        if action == "img":
            hq = len(parts) > 4 and parts[4] == "hq"
            await query.answer("Генерирую иллюстрацию…")
            await bot.send_message(
                chat_id,
                f"🖼 Генерирую иллюстрацию ({'Sunburst HQ' if hq else 'Flare'}) и проверяю достоверность…",
            )

            async def _img() -> None:
                try:
                    upd, ver, media, issues, warn = await service.generate_illustration(
                        uid, post_id, high_quality=hq
                    )
                    await send_post_preview(chat_id, upd, ver)
                    if issues:
                        await bot.send_message(
                            chat_id, "🔍 Замечания vision-контроля: " + "; ".join(issues)
                        )
                    if warn:
                        await bot.send_message(chat_id, "⚠️ Расход бюджета превысил порог предупреждения.")
                except Exception as exc:
                    await bot.send_message(chat_id, f"❌ Не удалось создать изображение: {exc}")

            spawn(_img())
            return

        if action == "ext":
            target = parts[4] if len(parts) > 4 else "nano_banana"
            await query.answer("Готовлю промпт…")

            async def _ext() -> None:
                try:
                    brief, _warn = await service.prepare_external_visual_brief(uid, post_id, target)
                    await bot.send_message(chat_id, f"📋 ТЗ для {target} (пост #{post_id}):\n\n{brief}")
                except Exception as exc:
                    await bot.send_message(chat_id, f"❌ Ошибка подготовки промпта: {exc}")

            spawn(_ext())
            return

        if action == "reject":
            await query.answer("Пост отклонён.")
            service.reject_post(uid, post_id, reason="Отклонено владельцем")
            await bot.send_message(chat_id, f"❌ Пост #{post_id} отклонён.", reply_markup=main_menu_keyboard())

    @router.message(F.voice | F.text | F.photo | F.video)
    async def on_owner_input(message: types.Message) -> None:
        uid = message.from_user.id if message.from_user else None
        if not is_owner(uid):
            await message.answer("Доступ разрешён только владельцу канала.")
            return
        assert uid is not None
        chat_id = message.chat.id
        state = pending_input.pop(uid, ("initiative", None))
        mode_action, target_post_id = state

        # Handle attaching user photo/video to existing post (works even at budget cap!)
        if mode_action == "attach_media" and target_post_id is not None:
            if not (message.photo or message.video):
                await message.answer("Ожидалось фото или видео. Нажмите кнопку ещё раз.")
                return
            config.ensure_dirs()
            if message.photo:
                tg_id = message.photo[-1].file_id
                mtype = "photo"
                ext = ".jpg"
            else:
                assert message.video is not None
                tg_id = message.video.file_id
                mtype = "video"
                ext = ".mp4"
            fpath = config.media_dir / f"user_{target_post_id}_{uuid.uuid4().hex[:8]}{ext}"
            await bot.download(tg_id, destination=str(fpath))
            upd, ver, _m = service.attach_user_media(
                uid, target_post_id, str(fpath), mtype, telegram_file_id=tg_id
            )
            await send_post_preview(chat_id, upd, ver)
            return

        async def _handle_text_or_voice() -> None:
            try:
                user_text = (message.text or message.caption or "").strip()
                if message.voice:
                    buf_path = config.media_dir / f"voice_{uuid.uuid4().hex[:8]}.ogg"
                    config.ensure_dirs()
                    await bot.download(message.voice.file_id, destination=str(buf_path))
                    user_text = await service.transcribe_voice(
                        uid, buf_path.read_bytes(), post_id=target_post_id
                    )
                    await bot.send_message(chat_id, f"🎤 Расшифровка:\n{user_text}")

                user_media: list[tuple[str, str, str | None]] = []
                if message.photo or message.video:
                    config.ensure_dirs()
                    if message.photo:
                        tg_id = message.photo[-1].file_id
                        mtype, ext = "photo", ".jpg"
                    else:
                        assert message.video is not None
                        tg_id = message.video.file_id
                        mtype, ext = "video", ".mp4"
                    fpath = config.media_dir / f"init_{uuid.uuid4().hex[:8]}{ext}"
                    await bot.download(tg_id, destination=str(fpath))
                    user_media.append((str(fpath), mtype, tg_id))

                if mode_action == "revise" and target_post_id is not None:
                    upd, ver, scope, _warn = await service.revise_post_text(
                        uid, target_post_id, user_text
                    )
                    note = (
                        "📌 Сохранено как постоянное правило."
                        if scope == MemoryScope.GLOBAL
                        else "✏️ Применено только к этому посту."
                    )
                    await bot.send_message(chat_id, note)
                    await send_post_preview(chat_id, upd, ver)
                elif mode_action == "verdict_reply" and target_post_id is not None:
                    upd, ver, _warn = await service.complete_verdict_post(
                        uid, target_post_id, user_text
                    )
                    await send_post_preview(chat_id, upd, ver)
                else:
                    upd, ver, _warn = await service.create_initiative_post(
                        uid, user_text, user_media=user_media
                    )
                    await send_post_preview(chat_id, upd, ver)
            except Exception as exc:
                await bot.send_message(chat_id, f"❌ Ошибка обработки: {exc}")

        await message.answer("⏳ Принял, работаю…")
        spawn(_handle_text_or_voice())

    @router.message_reaction_count()
    async def on_reaction_count(event: types.MessageReactionCountUpdated) -> None:
        counts: dict[str, int] = {}
        for rc in event.reactions:
            key = getattr(rc.type, "emoji", None) or getattr(rc.type, "custom_emoji_id", "other")
            counts[str(key)] = int(rc.total_count)
        publisher.record_reaction_count_update(int(event.message_id), counts)

    return router


async def scheduler_loop(
    config: EditorialConfig, publisher: ChannelPublisher, bot: Bot
) -> None:
    while True:
        try:
            report = await publisher.process_due_schedules()
            if config.owner_tg_id > 0:
                for pid in report["published"]:
                    await bot.send_message(
                        config.owner_tg_id, f"📢 Запланированный пост #{pid} опубликован в канал."
                    )
                for pid in report["overdue_held"]:
                    await bot.send_message(
                        config.owner_tg_id,
                        f"⏰ Пост #{pid} пропустил слот более чем на {config.late_publish_window_minutes} мин "
                        "и переведён в AWAITING_APPROVAL (ночью сам не выпускаю).",
                    )
                for pid in report["delivery_unknown"]:
                    await bot.send_message(
                        config.owner_tg_id,
                        f"⚠️ Пост #{pid} в статусе DELIVERY_UNKNOWN. Автоповтор запрещён — проверьте канал.",
                    )
        except Exception:
            logger.exception("Scheduler loop tick failed")
        await asyncio.sleep(config.scheduler_poll_seconds)
