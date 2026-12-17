"""Telegram Bot interface (aiogram 3) for 'Редакция | 25 лет стройки' v0.1 (R01–R18 hardened)."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
from typing import Any
import uuid

from aiogram import Bot, F, Router, types
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    LinkPreviewOptions,
)

from .assistant import PersonalAssistantService, extract_document_text
from .budget import BudgetExceededError, BudgetGuard
from .config import EditorialConfig
from .db import EditorialDB
from .memory import EditorialMemory
from .models import (
    DeliveryMode,
    MediaRecord,
    MemoryScope,
    PROTECTED_STATUSES,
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

STATUS_LABELS: dict[str, str] = {
    str(PostStatus.IDEA): "Идея",
    str(PostStatus.DRAFT): "Черновик",
    str(PostStatus.AWAITING_APPROVAL): "Ждёт утверждения",
    str(PostStatus.SCHEDULED): "Запланирован",
    str(PostStatus.PUBLISHING): "Публикуется…",
    str(PostStatus.PUBLISHED): "Опубликован",
    str(PostStatus.DELIVERY_UNKNOWN): "⚠️ Требует сверки",
    str(PostStatus.REJECTED): "Отклонён",
    str(PostStatus.FAILED): "Ошибка",
}

MODE_LABELS: dict[str, str] = {
    "autonomous": "Автономный",
    "verdict": "Вердикт 15 сек",
    "initiative": "Своя мысль",
}

FORMAT_LABELS: dict[DeliveryMode, str] = {
    DeliveryMode.TEXT_ONLY: "Только текст",
    DeliveryMode.SINGLE_PHOTO_CAPTION: "Фото с подписью",
    DeliveryMode.SINGLE_VIDEO_CAPTION: "Видео с подписью",
    DeliveryMode.MEDIA_GROUP_CAPTION: "Альбом с подписью",
    DeliveryMode.MEDIA_THEN_TEXT: "Фото + текст (2 сообщения подряд)",
    DeliveryMode.TOO_LONG: "⚠️ Слишком длинный (>4096)",
}


def _status_ru(status: str) -> str:
    return STATUS_LABELS.get(str(status), str(status))


def _mode_ru(mode: str) -> str:
    return MODE_LABELS.get(str(mode), str(mode))


async def verify_distinct_channels_via_telegram(bot: Bot, config: EditorialConfig) -> tuple[int, int | None]:
    """R12: Compare actual numeric chat.id via Telegram getChat (username vs numeric ID)."""
    main_chat = await bot.get_chat(config.channel_id)
    main_num_id = int(main_chat.id)
    test_num_id: int | None = None
    if config.test_channel_id:
        test_chat = await bot.get_chat(config.test_channel_id)
        test_num_id = int(test_chat.id)
        if test_num_id == main_num_id:
            raise RuntimeError(
                f"CHANNEL_ID ({config.channel_id}) и TEST_CHANNEL_ID ({config.test_channel_id}) "
                f"указывают на один и тот же Telegram-канал (id={main_num_id})!"
            )
    return main_num_id, test_num_id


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
        msg = await self.bot.send_message(
            chat_id=chat_id,
            text=text,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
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
                InlineKeyboardButton(text="💰 Бюджет", callback_data="ed:budget"),
                InlineKeyboardButton(text="💾 Память", callback_data="ed:export"),
                InlineKeyboardButton(text="🎙 Помощник", callback_data="as:mode:assistant"),
            ],
        ]
    )


def assistant_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🎨 Студия картинок / Дом / Открытки", callback_data="as:studio"
                )
            ],
            [
                InlineKeyboardButton(text="🧠 Моя память", callback_data="as:memory"),
                InlineKeyboardButton(text="🧹 Новый диалог", callback_data="as:new"),
            ],
            [
                InlineKeyboardButton(text="💰 Бюджет", callback_data="ed:budget"),
                InlineKeyboardButton(
                    text="📢 Редакция «25 лет стройки»", callback_data="as:mode:editorial"
                ),
            ],
        ]
    )


def assistant_studio_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🖼 Открытка / Карточка (верт. 2:3)", callback_data="as:img:card"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🏠 Дом / Интерьер / Фасад (гориз. 3:2)", callback_data="as:img:home"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🎭 Аватарка / Квадрат (1:1)", callback_data="as:img:avatar"
                )
            ],
            [
                InlineKeyboardButton(
                    text="✏️ Переделать моё фото (дом/комната)", callback_data="as:img:edit"
                )
            ],
            [InlineKeyboardButton(text="⬅️ Назад к помощнику", callback_data="as:mode:assistant")],
        ]
    )


def assistant_reply_keyboard(reply_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🎨 Сделать открытку / картинку", callback_data=f"as:card:{reply_id}"
                ),
                InlineKeyboardButton(text="🔊 Озвучить", callback_data=f"as:tts:{reply_id}"),
            ]
        ]
    )


def post_card_keyboard(
    post: PostRecord,
    version: PostVersionRecord,
    has_test_channel: bool,
    *,
    allow_main_publish: bool = True,
    has_gemini_image: bool = False,
) -> InlineKeyboardMarkup:
    pid = post.id
    vid = version.id

    # Special reconciliation-only keyboard bound to exact delivery_attempt_id (R02, Rec #2)
    if post.status == PostStatus.DELIVERY_UNKNOWN:
        attempt = post.delivery_attempt_id or "none"
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✅ Подтвердить: вышло в канал",
                        callback_data=f"ed:reconcile:{pid}:{attempt}:yes",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="↩️ Не вышло: вернуть на утверждение",
                        callback_data=f"ed:reconcile:{pid}:{attempt}:no",
                    )
                ],
                [InlineKeyboardButton(text="📋 К очереди", callback_data="ed:queue")],
            ]
        )

    if post.status in (PostStatus.PUBLISHED, PostStatus.PUBLISHING):
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="📋 К очереди", callback_data="ed:queue")]
            ]
        )

    rows: list[list[InlineKeyboardButton]] = []
    # R13: Hide production approval/schedule/publish buttons while main channel publish is disabled!
    if allow_main_publish:
        rows.append(
            [
                InlineKeyboardButton(text="✅ В расписание", callback_data=f"ed:approve:{pid}:{vid}"),
                InlineKeyboardButton(text="🚀 Сейчас в канал", callback_data=f"ed:pubnow:{pid}:{vid}"),
            ]
        )
        if post.status == PostStatus.SCHEDULED:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="📅 Перенести на следующий слот", callback_data=f"ed:resched:{pid}:{vid}"
                    )
                ]
            )
    if has_test_channel:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🧪 В тест-канал (#{pid})", callback_data=f"ed:pubtest:{pid}:{vid}"
                )
            ]
        )
    rows.extend(
        [
            [
                InlineKeyboardButton(text=f"🎤 Правка (#{pid})", callback_data=f"ed:revise:{pid}:{vid}"),
                InlineKeyboardButton(text=f"🖼 Фото (#{pid})", callback_data=f"ed:img:{pid}:{vid}:std"),
                InlineKeyboardButton(text=f"✨ HQ (#{pid})", callback_data=f"ed:img:{pid}:{vid}:hq"),
            ],
            [
                InlineKeyboardButton(
                    text=(
                        f"🍌 Фото Nano Banana (#{pid})"
                        if has_gemini_image
                        else "🍌 Промпт Nano Banana"
                    ),
                    callback_data=(
                        f"ed:img_nb:{pid}:{vid}"
                        if has_gemini_image
                        else f"ed:ext:{pid}:{vid}:nano_banana"
                    ),
                ),
                InlineKeyboardButton(
                    text="🎬 Сценарий Flow", callback_data=f"ed:ext:{pid}:{vid}:google_flow"
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"📎 Свои медиа (#{pid})", callback_data=f"ed:media:{pid}:{vid}"
                ),
                InlineKeyboardButton(text=f"❌ Отклонить (#{pid})", callback_data=f"ed:reject:{pid}:{vid}"),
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
    assistant: PersonalAssistantService | None = None,
) -> Router:
    router = Router()
    assistant_svc = assistant or PersonalAssistantService(
        config=config, budget=budget, providers=providers
    )
    # R14: Store (action, post_id, expected_base_version_id) per owner chat.
    pending_input: dict[int, tuple[str, int | None, int | None]] = {}
    # Personal assistant sub-state per owner: None | ("studio", size, hint) | ("edit_wait_photo",) | ("edit_wait_prompt", photo_bytes) | ("mem_add",)
    assistant_pending: dict[int, tuple[Any, ...]] = {}
    topic_choices: dict[int, list[tuple[str, str]]] = {}
    background_tasks: set[asyncio.Task[Any]] = set()

    def get_bot_mode() -> str:
        saved = db.get_setting("bot_mode")
        if saved in ("assistant", "editorial"):
            return saved
        return "assistant" if config.default_bot_mode == "assistant" else "editorial"

    def set_bot_mode(mode: str) -> str:
        clean = "assistant" if mode == "assistant" else "editorial"
        db.set_setting("bot_mode", clean)
        return clean

    def is_owner_private(user_id: int | None, chat: Any) -> bool:
        """R06: Strictly enforce owner user ID AND private chat with owner."""
        if user_id is None or config.owner_tg_id <= 0 or user_id != config.owner_tg_id:
            return False
        if chat is None:
            return False
        chat_type = getattr(chat, "type", None)
        chat_id = getattr(chat, "id", None)
        return chat_type == "private" and chat_id == config.owner_tg_id

    def spawn(coro: Any) -> None:
        task = asyncio.create_task(coro)
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)

    async def send_post_preview(post: PostRecord, version: PostVersionRecord) -> None:
        owner_chat = config.owner_tg_id
        media_items = db.get_media_ordered(version.media_ids)
        mode = classify_delivery_mode(version.text, [m.media_type for m in media_items])
        summary = budget.get_summary(post_id=post.id)

        topic_short = post.topic[:80]
        header = (
            f"🏗 Пост #{post.id} (версия {version.version_no})\n"
            f"📌 Тема: {topic_short}\n"
            f"Статус: {_status_ru(post.status)} · Режим: {_mode_ru(post.mode)}\n"
            f"Длина: {len(version.text)} симв. · Формат: {FORMAT_LABELS.get(mode, mode.value)}\n"
            f"Расход поста: ~${summary.get('post_spend_usd', 0.0):.2f} · "
            f"Месяц: ~${summary['monthly_spend_usd']:.2f}/${summary['monthly_limit_usd']:.2f}"
        )
        if post.scheduled_at:
            header += f"\n📅 Слот: {post.scheduled_at} ({post.target_channel or config.channel_id})"
        if post.delivery_error:
            header += f"\n⚠️ Примечание: {post.delivery_error}"
        if mode == DeliveryMode.TOO_LONG:
            header += (
                f"\n⚠️ Текст превышает {TELEGRAM_MESSAGE_LIMIT} симв. — перед утверждением "
                "нужно сократить или разделить на 2 поста."
            )

        preview_banner = (
            f"👁 Предпросмотр · Пост #{post.id} «{post.topic[:55]}» (v{version.version_no})\n"
            "Ниже 2 сообщения подряд (фото + текст) — ровно так длинный пост выйдет в канале:"
            if mode == DeliveryMode.MEDIA_THEN_TEXT
            else f"👁 Предпросмотр · Пост #{post.id} «{post.topic[:55]}» (v{version.version_no}) — так выйдет в канале:"
        )
        await bot.send_message(owner_chat, preview_banner)

        sender = AiogramTelegramSender(bot)
        no_preview = LinkPreviewOptions(is_disabled=True)
        if mode == DeliveryMode.TEXT_ONLY:
            await bot.send_message(owner_chat, version.text, link_preview_options=no_preview)
        elif mode == DeliveryMode.SINGLE_PHOTO_CAPTION:
            await sender.send_photo(str(owner_chat), media_items[0], caption=version.text)
        elif mode == DeliveryMode.SINGLE_VIDEO_CAPTION:
            await sender.send_video(str(owner_chat), media_items[0], caption=version.text)
        elif mode == DeliveryMode.MEDIA_GROUP_CAPTION:
            await sender.send_media_group(str(owner_chat), media_items, caption=version.text)
        elif mode == DeliveryMode.MEDIA_THEN_TEXT:
            if len(media_items) == 1:
                if media_items[0].media_type == "video":
                    await sender.send_video(str(owner_chat), media_items[0], caption=None)
                else:
                    await sender.send_photo(str(owner_chat), media_items[0], caption=None)
            else:
                await sender.send_media_group(str(owner_chat), media_items, caption=None)
            await bot.send_message(owner_chat, version.text, link_preview_options=no_preview)
        else:
            await bot.send_message(
                owner_chat,
                version.text[:4000] + "\n…[обрезано в превью]",
                link_preview_options=no_preview,
            )

        await bot.send_message(
            owner_chat,
            header,
            reply_markup=post_card_keyboard(
                post,
                version,
                has_test_channel=bool(config.test_channel_id),
                allow_main_publish=config.allow_main_channel_publish,
                has_gemini_image=bool(config.gemini_api_key and service.gemini_image_provider),
            ),
        )

    async def send_queue_view() -> None:
        owner_chat = config.owner_tg_id
        all_posts = db.list_posts(limit=25)
        posts = [p for p in all_posts if p.status != PostStatus.REJECTED][:10]
        if not posts:
            await bot.send_message(
                owner_chat, "Активных черновиков пока нет.", reply_markup=main_menu_keyboard()
            )
            return
        lines = ["📋 Активные материалы (нажмите, чтобы открыть карточку):"]
        rows: list[list[InlineKeyboardButton]] = []
        for p in posts:
            slot = f" | 📅 {p.scheduled_at[:16]}" if p.scheduled_at else ""
            st_ru = _status_ru(p.status)
            lines.append(f"• #{p.id} [{st_ru}] {p.topic[:55]}{slot}")
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"📄 #{p.id} · {p.topic[:34]}",
                        callback_data=f"ed:open:{p.id}",
                    )
                ]
            )
        rows.append([InlineKeyboardButton(text="⬅️ Меню", callback_data="ed:menu")])
        await bot.send_message(
            owner_chat, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
        )

    async def send_budget_view() -> None:
        owner_chat = config.owner_tg_id
        s = budget.get_summary()
        strict_flag = "включён (2-й проход)" if config.enable_strict_editor else "отключён"
        nb_flag = (
            f"подключён ({config.gemini_image_model})"
            if config.gemini_api_key
            else "режим промптов (нужен GEMINI_API_KEY)"
        )
        await bot.send_message(
            owner_chat,
            "💰 Оценочный бюджет и модели\n"
            f"Расход за месяц (оценка): ~${s['monthly_spend_usd']:.2f} / ${s['monthly_limit_usd']:.2f}\n"
            f"Порог предупреждения: ${s['warn_threshold_usd']:.2f}\n"
            f"Текст/Vision: {config.openai_text_model}\n"
            f"Злой редактор: {strict_flag}\n"
            f"Фото OpenAI: {config.openai_image_model_default} (HQ: {config.openai_image_model_hq})\n"
            f"Nano Banana: {nb_flag}\n"
            f"Распознавание речи: {config.openai_stt_model}\n"
            f"Озвучка (TTS): {config.openai_tts_model} ({config.openai_tts_voice})",
            reply_markup=(
                assistant_menu_keyboard() if get_bot_mode() == "assistant" else main_menu_keyboard()
            ),
        )

    async def send_assistant_welcome(target_chat: int) -> None:
        s = budget.get_summary()
        mem_cnt = len(assistant_svc.store.list_memories())
        await bot.send_message(
            target_chat,
            "🎙 Личный ИИ-помощник Дмитрия\n"
            f"Модель: {config.openai_text_model} · Картинки: {config.openai_image_model_hq}\n"
            f"Бюджет месяца (оценка): ~${s['monthly_spend_usd']:.2f} / ${s['monthly_limit_usd']:.2f} · "
            f"В памяти: {mem_cnt} заметок\n\n"
            "Просто пишите, диктуйте голосовое, кидайте фото или PDF/Word:\n"
            "• 🎉 Поздравления родне и друзьям (сразу 3 живых варианта + открытка по кнопке)\n"
            "• 🍳 Рецепты, подарки, быт, поиск актуальной инфы в сети\n"
            "• 📄 Разбор смет, договоров, PDF и фото (подвохи, цифры, готовые письма)\n"
            "• 🎨 Студия картинок — открытки, дизайн дома по вашему фото, карточки и аватарки ботов\n"
            "• 🧠 Начните с «Запомни: …» — сохраню навсегда (ДР родни, дела, размеры)",
            reply_markup=assistant_menu_keyboard(),
        )

    async def send_editorial_welcome(target_chat: int) -> None:
        summary = budget.get_summary()
        main_flag = "включена" if config.allow_main_channel_publish else "отключена (только тест)"
        prof_note = (
            ""
            if memory.profile_loaded_from_file
            else "\n⚠️ editorial_profile.json не найден (базовые правила)."
        )
        await bot.send_message(
            target_chat,
            "🏗 Редакция «25 лет стройки» (v0.1)\n"
            f"Канал: {config.channel_id} (публикация: {main_flag})\n"
            f"Оценочный бюджет месяца: ~${summary['monthly_spend_usd']:.2f} / ${summary['monthly_limit_usd']:.2f}\n\n"
            "Как пользоваться:\n"
            "• 🤖 Автономный пост — бот сам выберет тему и напишет пост\n"
            "• 💡 Вердикт (15 сек) — бот задаст 1 вопрос, вы наговорите короткий ответ\n"
            "• ✍️ Своя мысль — пришлите текст, голос или фото со стройки"
            + prof_note,
            reply_markup=main_menu_keyboard(),
        )

    async def send_memory_view(target_chat: int) -> None:
        mems = assistant_svc.store.list_memories()
        if not mems:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="➕ Добавить заметку", callback_data="as:mem_add")],
                    [InlineKeyboardButton(text="⬅️ Назад к помощнику", callback_data="as:mode:assistant")],
                ]
            )
            await bot.send_message(
                target_chat,
                "🧠 Личная память пока пуста.\n\n"
                "Нажмите «➕ Добавить заметку» или просто скажите/напишите в чате:\n"
                "«Запомни: у тёти Лены ДР 14 марта, любит сад и цветы».",
                reply_markup=kb,
            )
            return
        lines = ["🧠 Личная память Дмитрия (учитывается во всех ответах):"]
        rows: list[list[InlineKeyboardButton]] = []
        for item in mems[-15:]:
            mid = item["id"]
            txt = str(item.get("text", ""))
            lines.append(f"• #{mid}: {txt}")
            rows.append(
                [InlineKeyboardButton(text=f"🗑 Удалить #{mid}", callback_data=f"as:mem_del:{mid}")]
            )
        rows.append([InlineKeyboardButton(text="➕ Добавить заметку", callback_data="as:mem_add")])
        rows.append([InlineKeyboardButton(text="⬅️ Назад к помощнику", callback_data="as:mode:assistant")])
        await bot.send_message(
            target_chat,
            "\n".join(lines)[:4000],
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )

    async def send_chunked_reply(
        target_chat: int, text: str, *, reply_markup: InlineKeyboardMarkup | None = None
    ) -> None:
        clean = (text or "").strip() or "Готово."
        no_preview = LinkPreviewOptions(is_disabled=True)
        chunks: list[str] = []
        while len(clean) > 3900:
            cut = clean.rfind("\n", 0, 3900)
            if cut < 1500:
                cut = 3900
            chunks.append(clean[:cut].strip())
            clean = clean[cut:].strip()
        if clean:
            chunks.append(clean)
        for idx, chunk in enumerate(chunks):
            kb = reply_markup if idx == len(chunks) - 1 else None
            await bot.send_message(
                target_chat, chunk, reply_markup=kb, link_preview_options=no_preview
            )

    @router.message(Command("start", "menu"))
    async def cmd_menu(message: types.Message) -> None:
        uid = message.from_user.id if message.from_user else None
        if not is_owner_private(uid, message.chat):
            return
        assert uid is not None
        assistant_pending.pop(uid, None)
        if get_bot_mode() == "assistant":
            await send_assistant_welcome(config.owner_tg_id)
        else:
            await send_editorial_welcome(config.owner_tg_id)

    @router.message(Command("assistant"))
    async def cmd_assistant(message: types.Message) -> None:
        uid = message.from_user.id if message.from_user else None
        if not is_owner_private(uid, message.chat):
            return
        assert uid is not None
        pending_input.pop(uid, None)
        assistant_pending.pop(uid, None)
        set_bot_mode("assistant")
        await send_assistant_welcome(config.owner_tg_id)

    @router.message(Command("editorial"))
    async def cmd_editorial(message: types.Message) -> None:
        uid = message.from_user.id if message.from_user else None
        if not is_owner_private(uid, message.chat):
            return
        assert uid is not None
        assistant_pending.pop(uid, None)
        set_bot_mode("editorial")
        await send_editorial_welcome(config.owner_tg_id)

    @router.message(Command("studio", "image"))
    async def cmd_studio(message: types.Message) -> None:
        uid = message.from_user.id if message.from_user else None
        if not is_owner_private(uid, message.chat):
            return
        assert uid is not None
        set_bot_mode("assistant")
        assistant_pending.pop(uid, None)
        await bot.send_message(
            config.owner_tg_id,
            f"🎨 Студия картинок ({config.openai_image_model_hq})\nВыберите формат или действие:",
            reply_markup=assistant_studio_keyboard(),
        )

    @router.message(Command("memory", "remember"))
    async def cmd_memory(message: types.Message) -> None:
        uid = message.from_user.id if message.from_user else None
        if not is_owner_private(uid, message.chat):
            return
        assert uid is not None
        set_bot_mode("assistant")
        await send_memory_view(config.owner_tg_id)

    @router.message(Command("new"))
    async def cmd_new_dialog(message: types.Message) -> None:
        uid = message.from_user.id if message.from_user else None
        if not is_owner_private(uid, message.chat):
            return
        assert uid is not None
        assistant_pending.pop(uid, None)
        assistant_svc.store.clear_history()
        set_bot_mode("assistant")
        await bot.send_message(
            config.owner_tg_id,
            "🧹 Контекст диалога очищен (долгая память сохранена). О чём поговорим?",
            reply_markup=assistant_menu_keyboard(),
        )

    @router.message(Command("queue"))
    async def cmd_queue(message: types.Message) -> None:
        uid = message.from_user.id if message.from_user else None
        if not is_owner_private(uid, message.chat):
            return
        await send_queue_view()

    @router.message(Command("budget"))
    async def cmd_budget(message: types.Message) -> None:
        uid = message.from_user.id if message.from_user else None
        if not is_owner_private(uid, message.chat):
            return
        await send_budget_view()

    @router.callback_query(F.data.startswith("ed:"))
    async def on_callback(query: types.CallbackQuery) -> None:
        uid = query.from_user.id if query.from_user else None
        chat = query.message.chat if query.message else None
        if not is_owner_private(uid, chat):
            await query.answer("Управление доступно только в личном чате владельца.", show_alert=True)
            return
        assert uid is not None
        owner_chat = config.owner_tg_id
        parts = (query.data or "").split(":")
        action = parts[1] if len(parts) > 1 else ""

        if action == "queue":
            await query.answer()
            await send_queue_view()
            return

        if action == "menu":
            await query.answer()
            await bot.send_message(
                owner_chat, "🏗 Главное меню редакции:", reply_markup=main_menu_keyboard()
            )
            return

        if action == "open" and len(parts) >= 3:
            await query.answer()
            post_id = int(parts[2])
            post = db.get_post(post_id)
            if not post:
                await bot.send_message(owner_chat, f"Пост #{post_id} не найден.")
                return
            ver = db.get_active_version(post_id)
            if not ver:
                await bot.send_message(
                    owner_chat,
                    f"Пост #{post.id} [{post.status}] пока без текстовой версии.\nТема: {post.topic}",
                    reply_markup=main_menu_keyboard(),
                )
                return
            await send_post_preview(post, ver)
            return

        if action == "reconcile" and len(parts) >= 4:
            post_id = int(parts[2])
            # R21: Require explicit delivery_attempt_id (reject legacy 4-part ed:reconcile:<pid>:yes|no)
            if len(parts) < 5 or parts[3] in ("", "none"):
                await query.answer(
                    "Устаревшая кнопка ручной сверки. Откройте актуальную карточку из очереди.",
                    show_alert=True,
                )
                return
            attempt_id = parts[3]
            delivered = parts[4] == "yes"
            try:
                upd = service.resolve_delivery_unknown(
                    uid,
                    post_id,
                    delivered=delivered,
                    expected_attempt_id=attempt_id,
                    require_attempt_match=True,
                )
                await query.answer("Статус обновлён.")
                await bot.send_message(
                    owner_chat,
                    f"🔧 Пост #{upd.id} переведён в статус {upd.status} после ручной сверки.",
                    reply_markup=main_menu_keyboard(),
                )
            except Exception as exc:
                await query.answer(str(exc)[:180], show_alert=True)
            return

        if action == "budget":
            await query.answer()
            await send_budget_view()
            return

        if action == "export":
            await query.answer("Готовлю экспорт…")
            payload = db.export_memory_and_archive()
            raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            await bot.send_document(
                owner_chat,
                BufferedInputFile(raw, filename="editorial_memory_archive_export.json"),
                caption="Экспорт редакционной памяти и архива (без секретов).",
            )
            return

        if action == "new_auto":
            await query.answer("Подбираю 3 сильные темы…")
            await bot.send_message(owner_chat, "🤖 Ищу 3 свежие темы для канала…")

            async def _propose() -> None:
                try:
                    options, warn = await service.propose_topic_options(uid)
                    topic_choices[uid] = options
                    lines = ["🎯 Выберите тему для следующего поста:\n"]
                    rows: list[list[InlineKeyboardButton]] = []
                    nums = ["1️⃣", "2️⃣", "3️⃣"]
                    for idx, (title, angle) in enumerate(options):
                        badge = nums[idx] if idx < len(nums) else f"{idx + 1}."
                        lines.append(f"{badge} {title}" + (f"\n   — {angle}" if angle else ""))
                        rows.append(
                            [
                                InlineKeyboardButton(
                                    text=f"{badge} {title[:44]}",
                                    callback_data=f"ed:pick_topic:{idx}",
                                )
                            ]
                        )
                    rows.append(
                        [
                            InlineKeyboardButton(
                                text="🔄 Другие 3 темы", callback_data="ed:new_auto"
                            ),
                            InlineKeyboardButton(text="⬅️ Меню", callback_data="ed:menu"),
                        ]
                    )
                    lines.append(
                        "\nНажмите на тему — сразу напишу пост и прогоню через строгого редактора."
                    )
                    await bot.send_message(
                        owner_chat,
                        "\n".join(lines),
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                    )
                    if warn:
                        await bot.send_message(
                            owner_chat, "⚠️ Оценочный расход бюджета превысил порог предупреждения."
                        )
                except (BudgetExceededError, OperationBusyError, Exception) as exc:
                    await bot.send_message(owner_chat, f"❌ Не удалось подобрать темы: {exc}")

            spawn(_propose())
            return

        if action == "pick_topic" and len(parts) >= 3:
            idx = int(parts[2])
            choices = topic_choices.get(uid) or []
            if idx < 0 or idx >= len(choices):
                await query.answer("Список тем устарел — нажмите «Автономный пост» ещё раз.", show_alert=True)
                return
            title, angle = choices[idx]
            hint = f"{title}. Угол: {angle}" if angle else title
            await query.answer("Пишу пост…")
            editor_note = " + правка строгим редактором" if config.enable_strict_editor else ""
            await bot.send_message(
                owner_chat,
                f"✍️ Пишу пост по теме «{title}»{editor_note}…",
            )

            async def _write_picked() -> None:
                try:
                    post, ver, warn = await service.create_autonomous_post(uid, topic_hint=hint)
                    db.update_post_topic(post.id, title)
                    post = db.get_post(post.id) or post
                    await send_post_preview(post, ver)
                    if warn:
                        await bot.send_message(
                            owner_chat, "⚠️ Оценочный расход бюджета превысил порог предупреждения."
                        )
                except (BudgetExceededError, OperationBusyError, Exception) as exc:
                    await bot.send_message(owner_chat, f"❌ Не удалось подготовить пост: {exc}")

            spawn(_write_picked())
            return

        if action == "new_verdict":
            await query.answer("Подбираю тему и вопрос…")
            await bot.send_message(owner_chat, "💡 Подбираю тему для 15-секундного вердикта…")

            async def _job() -> None:
                try:
                    post, question, _warn = await service.propose_verdict_topic(uid)
                    pending_input[uid] = ("verdict_reply", post.id, None)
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
                        owner_chat,
                        f"💡 Тема #{post.id}: {post.topic}\n\n"
                        f"Вопрос на 15 секунд:\n{question}\n\n"
                        "Отправьте короткое голосовое или текст в ответ.",
                        reply_markup=kb,
                    )
                except Exception as exc:
                    await bot.send_message(owner_chat, f"❌ Ошибка подбора темы: {exc}")

            spawn(_job())
            return

        if action == "new_init":
            await query.answer()
            pending_input[uid] = ("initiative", None, None)
            await bot.send_message(
                owner_chat,
                "✍️ Отправьте голосовое, текст, фото (можно без подписи) или видео — соберу черновик.",
            )
            return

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
                    await send_post_preview(post, ver)
                except Exception as exc:
                    await bot.send_message(owner_chat, f"❌ Ошибка: {exc}")

            spawn(_job())
            return

        post = db.get_post(post_id)
        if not post or post.active_version_id != version_id:
            await query.answer(
                "Эта версия поста устарела. Используйте кнопки последней версии.", show_alert=True
            )
            return

        if PostStatus(post.status) in PROTECTED_STATUSES:
            await query.answer(
                f"Пост в защищённом статусе {post.status}. Обычные действия заблокированы.",
                show_alert=True,
            )
            return

        # R13: Block production queue/publish actions while ALLOW_MAIN_CHANNEL_PUBLISH=false!
        if action in ("approve", "resched", "pubnow") and not config.allow_main_channel_publish:
            await query.answer(
                "Боевая публикация отключена (ALLOW_MAIN_CHANNEL_PUBLISH=false). Используйте тест-канал.",
                show_alert=True,
            )
            return

        if action == "approve":
            try:
                if post.status == PostStatus.SCHEDULED and post.scheduled_at:
                    slot = post.scheduled_at
                else:
                    slot = service.next_publish_slot()
                updated, ver = service.approve_post(
                    uid,
                    post_id,
                    version_id,
                    scheduled_at=slot,
                    target_channel=config.channel_id,
                    allow_reschedule=False,
                )
                await query.answer("Утверждено и поставлено в расписание!")
                await bot.send_message(
                    owner_chat,
                    f"✅ Пост #{updated.id} (v{ver.version_no}) утверждён.\n"
                    f"📅 Выход в {updated.target_channel}: {updated.scheduled_at}",
                )
            except (ContentTooLongError, PermissionDeniedError, ValueError) as exc:
                await query.answer(str(exc)[:180], show_alert=True)
            return

        if action == "resched":
            try:
                # R17: Compute next slot strictly AFTER max(now, current scheduled_at) — never backwards!
                now_local = datetime.now(config.tz)
                anchor = now_local
                if post.scheduled_at:
                    cur_dt = datetime.fromisoformat(post.scheduled_at)
                    cur_dt = cur_dt.replace(tzinfo=config.tz) if cur_dt.tzinfo is None else cur_dt.astimezone(config.tz)
                    if cur_dt > anchor:
                        anchor = cur_dt
                new_slot = service.next_publish_slot(after=anchor)
                updated, ver = service.approve_post(
                    uid,
                    post_id,
                    version_id,
                    scheduled_at=new_slot,
                    target_channel=config.channel_id,
                    allow_reschedule=True,
                )
                await query.answer("Слот перенесён!")
                await bot.send_message(
                    owner_chat,
                    f"📅 Пост #{updated.id} (v{ver.version_no}) перенесён на {updated.scheduled_at}",
                )
            except Exception as exc:
                await query.answer(str(exc)[:180], show_alert=True)
            return

        if action == "pubtest":
            if not config.test_channel_id:
                await query.answer("Тестовый канал не настроен.", show_alert=True)
                return
            await query.answer("Отправляю в закрытый тестовый канал…")

            async def _pubtest() -> None:
                try:
                    outcome = await publisher.publish_to_test_channel(
                        post_id, expected_version_id=version_id
                    )
                    await bot.send_message(
                        owner_chat,
                        f"🧪 Пост #{post_id} «{post.topic[:55]}» отправлен в закрытый тестовый чат!\n"
                        "Проверьте, как он выглядит. Рабочий статус, расписание и архив не изменены.",
                    )
                except Exception as exc:
                    await bot.send_message(owner_chat, f"❌ Ошибка тестовой отправки: {exc}")

            spawn(_pubtest())
            return

        if action == "pubnow":
            await query.answer("Запускаю публикацию в канал…")

            async def _pub() -> None:
                try:
                    service.approve_post(
                        uid,
                        post_id,
                        version_id,
                        scheduled_at=None,
                        target_channel=config.channel_id,
                    )
                    outcome = await publisher.publish_approved_post(
                        post_id, expected_version_id=version_id
                    )
                    if outcome.published:
                        await bot.send_message(
                            owner_chat,
                            f"🚀 Опубликовано в {config.channel_id} (пост #{post_id}, "
                            f"media={outcome.post.published_media_ids}, text={outcome.post.published_text_message_id}).",
                        )
                    elif outcome.duplicate_skipped:
                        await bot.send_message(
                            owner_chat, f"ℹ️ Повтор пропущен: {outcome.error or 'уже опубликовано'}"
                        )
                    else:
                        await bot.send_message(
                            owner_chat,
                            f"⚠️ Статус {outcome.post.status}: {outcome.error}\n"
                            "Автоповтор отключён — проверьте канал вручную и откройте карточку из очереди.",
                        )
                except Exception as exc:
                    await bot.send_message(owner_chat, f"❌ Ошибка публикации: {exc}")

            spawn(_pub())
            return

        if action == "revise":
            await query.answer()
            # R14: Remember exact base version_id in pending_input
            pending_input[uid] = ("revise", post_id, version_id)
            await bot.send_message(
                owner_chat,
                f"🎤 Отправьте голосовую или текстовую правку для поста #{post_id} (v_id={version_id}).\n"
                "Подсказка: если нужно закрепить правило навсегда — начните со слов «Запомни на будущее: …».",
            )
            return

        if action == "media":
            await query.answer()
            pending_input[uid] = ("attach_media", post_id, version_id)
            await bot.send_message(
                owner_chat,
                f"📎 Отправьте фото или видео для поста #{post_id} (предыдущее утверждение будет сброшено).",
            )
            return

        if action == "img":
            hq = len(parts) > 4 and parts[4] == "hq"
            img_model_name = (
                config.openai_image_model_hq if hq else config.openai_image_model_default
            )
            await query.answer("Генерирую иллюстрацию…")
            await bot.send_message(
                owner_chat,
                f"🖼 Генерирую иллюстрацию для поста #{post_id} "
                f"({img_model_name}) и проверяю достоверность…",
            )

            async def _img() -> None:
                try:
                    upd, ver, _media, issues, warn = await service.generate_illustration(
                        uid, post_id, high_quality=hq, provider_name="openai"
                    )
                    await send_post_preview(upd, ver)
                    if issues:
                        await bot.send_message(
                            owner_chat, "🔍 Замечания vision-контроля: " + "; ".join(issues)
                        )
                    if warn:
                        await bot.send_message(
                            owner_chat, "⚠️ Оценочный расход бюджета превысил порог предупреждения."
                        )
                except Exception as exc:
                    await bot.send_message(owner_chat, f"❌ Не удалось создать изображение: {exc}")

            spawn(_img())
            return

        if action == "img_nb":
            await query.answer("Генерирую через Nano Banana…")
            await bot.send_message(
                owner_chat,
                f"🍌 Генерирую иллюстрацию для поста #{post_id} "
                f"через Nano Banana ({config.gemini_image_model}) и проверяю достоверность…",
            )

            async def _img_nb() -> None:
                try:
                    upd, ver, _media, issues, warn = await service.generate_illustration(
                        uid, post_id, high_quality=False, provider_name="gemini"
                    )
                    await send_post_preview(upd, ver)
                    if issues:
                        await bot.send_message(
                            owner_chat, "🔍 Замечания vision-контроля: " + "; ".join(issues)
                        )
                    if warn:
                        await bot.send_message(
                            owner_chat, "⚠️ Оценочный расход бюджета превысил порог предупреждения."
                        )
                except Exception as exc:
                    await bot.send_message(
                        owner_chat, f"❌ Не удалось создать изображение в Nano Banana: {exc}"
                    )

            spawn(_img_nb())
            return

        if action == "ext":
            target = parts[4] if len(parts) > 4 else "nano_banana"
            await query.answer("Готовлю промпт…")

            async def _ext() -> None:
                try:
                    brief, _warn = await service.prepare_external_visual_brief(uid, post_id, target)
                    await bot.send_message(
                        owner_chat, f"📋 ТЗ для {target} (пост #{post_id}):\n\n{brief}"
                    )
                except Exception as exc:
                    await bot.send_message(owner_chat, f"❌ Ошибка подготовки промпта: {exc}")

            spawn(_ext())
            return

        if action == "reject":
            try:
                service.reject_post(uid, post_id, reason="Отклонено владельцем")
                await query.answer("Пост отклонён.")
                await bot.send_message(
                    owner_chat, f"❌ Пост #{post_id} отклонён.", reply_markup=main_menu_keyboard()
                )
            except Exception as exc:
                await query.answer(str(exc)[:180], show_alert=True)

    @router.callback_query(F.data.startswith("as:"))
    async def on_assistant_callback(query: types.CallbackQuery) -> None:
        uid = query.from_user.id if query.from_user else None
        chat = query.message.chat if query.message else None
        if not is_owner_private(uid, chat):
            await query.answer("Доступно только в личном чате владельца.", show_alert=True)
            return
        assert uid is not None
        owner_chat = config.owner_tg_id
        parts = (query.data or "").split(":")
        action = parts[1] if len(parts) > 1 else ""

        if action == "mode":
            target_mode = parts[2] if len(parts) > 2 else "assistant"
            set_bot_mode(target_mode)
            pending_input.pop(uid, None)
            assistant_pending.pop(uid, None)
            await query.answer()
            if target_mode == "assistant":
                await send_assistant_welcome(owner_chat)
            else:
                await send_editorial_welcome(owner_chat)
            return

        if action == "new":
            assistant_pending.pop(uid, None)
            assistant_svc.store.clear_history()
            set_bot_mode("assistant")
            await query.answer("Новый диалог начат")
            await bot.send_message(
                owner_chat,
                "🧹 Контекст диалога очищен (долгая память сохранена). Слушаю вас!",
                reply_markup=assistant_menu_keyboard(),
            )
            return

        if action == "memory":
            await query.answer()
            await send_memory_view(owner_chat)
            return

        if action == "mem_add":
            await query.answer()
            set_bot_mode("assistant")
            assistant_pending[uid] = ("mem_add",)
            await bot.send_message(
                owner_chat,
                "🧠 Напишите или надиктуйте голосом, что запомнить (например: «У тёти Лены ДР 14 марта, любит дачу и цветы»).",
            )
            return

        if action == "mem_del" and len(parts) > 2:
            try:
                mid = int(parts[2])
            except ValueError:
                await query.answer("Некорректный ID", show_alert=True)
                return
            deleted = assistant_svc.store.delete_memory(mid)
            await query.answer("Удалено" if deleted else "Не найдено")
            await send_memory_view(owner_chat)
            return

        if action == "studio":
            await query.answer()
            set_bot_mode("assistant")
            assistant_pending.pop(uid, None)
            await bot.send_message(
                owner_chat,
                f"🎨 Студия картинок ({config.openai_image_model_hq})\n"
                "Выберите формат — потом просто напишите или надиктуйте идею:",
                reply_markup=assistant_studio_keyboard(),
            )
            return

        if action == "img" and len(parts) > 2:
            preset = parts[2]
            set_bot_mode("assistant")
            await query.answer()
            if preset == "edit":
                assistant_pending[uid] = ("edit_wait_photo",)
                await bot.send_message(
                    owner_chat,
                    "✏️ Пришлите фото (комнаты, фасада дома, участка или любую картинку) — "
                    "сразу с подписью, что поменять, или отдельно фото, а потом голосом/текстом задачу.",
                )
                return
            preset_map = {
                "card": (
                    "1024x1536",
                    "Вертикальная открытка/карточка 2:3, чистый премиальный дизайн",
                    "🖼 Опишите открытку или карточку (голосом или текстом) — нарисую в вертикальном формате 2:3.",
                ),
                "home": (
                    "1536x1024",
                    "Горизонтальная архитектурная или интерьерная визуализация 3:2, фотореализм",
                    "🏠 Опишите комнату, фасад, камин или участок (голосом или текстом) — сделаю фотореалистичный вариант 3:2.",
                ),
                "avatar": (
                    "1024x1024",
                    "Квадратная аватарка 1:1 с крупным чётким центральным образом без мелкого мусора",
                    "🎭 Опишите аватарку (для бота «Мяч», «Шарика» или канала) — нарисую квадрат 1:1.",
                ),
            }
            size, hint, prompt_msg = preset_map.get(preset, preset_map["card"])
            assistant_pending[uid] = ("studio", size, hint)
            await bot.send_message(owner_chat, prompt_msg)
            return

        if action == "card" and len(parts) > 2:
            reply_id = parts[2]
            await query.answer("Рисую открытку…")
            await bot.send_message(
                owner_chat,
                f"🎨 Рисую открытку / иллюстрацию к ответу ({config.openai_image_model_hq})…",
            )

            async def _draw_card() -> None:
                try:
                    ir, _prompt, warn = await assistant_svc.generate_card_for_reply(reply_id)
                    await bot.send_photo(
                        owner_chat,
                        BufferedInputFile(ir.image_bytes, filename=f"card_{reply_id}.jpg"),
                        caption=f"🎨 Готово! ({ir.model}, ~${ir.cost_usd:.2f})",
                    )
                    if warn:
                        await bot.send_message(
                            owner_chat, "⚠️ Оценочный расход бюджета превысил порог предупреждения."
                        )
                except Exception as exc:
                    await bot.send_message(owner_chat, f"❌ Не удалось нарисовать картинку: {exc}")

            spawn(_draw_card())
            return

        if action == "tts" and len(parts) > 2:
            reply_id = parts[2]
            await query.answer("Озвучиваю ответ…")

            async def _speak() -> None:
                try:
                    audio, warn = await assistant_svc.speak_reply(reply_id)
                    await bot.send_voice(
                        owner_chat,
                        BufferedInputFile(audio.audio_bytes, filename=f"voice_{reply_id}.ogg"),
                    )
                    if warn:
                        await bot.send_message(
                            owner_chat, "⚠️ Оценочный расход бюджета превысил порог предупреждения."
                        )
                except Exception as exc:
                    await bot.send_message(owner_chat, f"❌ Не удалось озвучить ответ: {exc}")

            spawn(_speak())
            return

    @router.message(F.voice | F.text | F.photo | F.video | F.document)
    async def on_owner_input(message: types.Message) -> None:
        uid = message.from_user.id if message.from_user else None
        if not is_owner_private(uid, message.chat):
            return
        assert uid is not None
        owner_chat = config.owner_tg_id

        msg_document = getattr(message, "document", None)
        # Ignore unknown slash-commands so they never trigger paid generation!
        if (
            not message.voice
            and not message.photo
            and not message.video
            and not msg_document
            and (message.text or "").strip().startswith("/")
        ):
            pending_input.pop(uid, None)
            assistant_pending.pop(uid, None)
            if get_bot_mode() == "assistant":
                await message.answer(
                    "Неизвестная команда. Доступны /assistant, /studio, /memory, /new, /editorial и /budget.",
                    reply_markup=assistant_menu_keyboard(),
                )
            else:
                await message.answer(
                    "Неизвестная команда. Доступны /menu, /queue, /budget и /assistant — все действия по кнопкам ниже.",
                    reply_markup=main_menu_keyboard(),
                )
            return

        # Route to Personal Assistant if active mode is 'assistant' AND no editorial pending_input is waiting
        if get_bot_mode() == "assistant" and uid not in pending_input:
            as_state = assistant_pending.pop(uid, None)

            # Fast two-step photo edit: user sent photo without caption -> ask for instructions
            if as_state and as_state[0] == "edit_wait_photo" and message.photo and not (message.caption or "").strip():
                try:
                    config.ensure_dirs()
                    tmp_path = config.media_dir / f"as_src_{uuid.uuid4().hex[:8]}.jpg"
                    await bot.download(message.photo[-1].file_id, destination=str(tmp_path))
                    raw_bytes = tmp_path.read_bytes()
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                    assistant_pending[uid] = ("edit_wait_prompt", raw_bytes)
                    await message.answer(
                        "📸 Фото получил! Теперь напишите или надиктуйте голосом, что именно поменять или в каком стиле перерисовать."
                    )
                except Exception as exc:
                    await message.answer(f"❌ Не удалось скачать фото: {exc}")
                return

            async def _handle_assistant() -> None:
                try:
                    user_text = (message.text or message.caption or "").strip()
                    if message.voice:
                        buf_path = config.media_dir / f"as_voice_{uuid.uuid4().hex[:8]}.ogg"
                        config.ensure_dirs()
                        try:
                            await bot.download(message.voice.file_id, destination=str(buf_path))
                            user_text = await service.transcribe_voice(
                                uid, buf_path.read_bytes(), post_id=None
                            )
                        finally:
                            try:
                                if buf_path.exists():
                                    buf_path.unlink()
                            except OSError:
                                pass
                        await bot.send_message(owner_chat, f"🎤 Услышал:\n{user_text}")

                    # Memory add sub-mode
                    if as_state and as_state[0] == "mem_add":
                        saved = assistant_svc.store.add_memory(user_text)
                        await bot.send_message(
                            owner_chat,
                            f"🧠 Запомнил (#{saved['id']}):\n«{saved['text']}»",
                            reply_markup=assistant_menu_keyboard(),
                        )
                        return

                    # Download attached photo if any
                    img_list: list[bytes] = []
                    if message.photo:
                        config.ensure_dirs()
                        p_path = config.media_dir / f"as_img_{uuid.uuid4().hex[:8]}.jpg"
                        try:
                            await bot.download(message.photo[-1].file_id, destination=str(p_path))
                            img_list.append(p_path.read_bytes())
                        finally:
                            try:
                                if p_path.exists():
                                    p_path.unlink()
                            except OSError:
                                pass

                    # Studio image generation sub-mode
                    if as_state and as_state[0] == "studio":
                        _, size, hint = as_state
                        ir, _prompt, warn = await assistant_svc.generate_studio_image(
                            user_text,
                            size=str(size),
                            style_hint=str(hint),
                            source_image_bytes=img_list[0] if img_list else None,
                        )
                        await bot.send_photo(
                            owner_chat,
                            BufferedInputFile(ir.image_bytes, filename="studio.jpg"),
                            caption=f"🎨 Готово! ({ir.model}, ~${ir.cost_usd:.2f})",
                            reply_markup=assistant_studio_keyboard(),
                        )
                        if warn:
                            await bot.send_message(
                                owner_chat, "⚠️ Оценочный расход бюджета превысил порог предупреждения."
                            )
                        return

                    # Studio photo edit sub-mode (photo+caption OR prompt after saved photo)
                    if as_state and as_state[0] in ("edit_wait_photo", "edit_wait_prompt"):
                        src_bytes = (
                            as_state[1]
                            if as_state[0] == "edit_wait_prompt"
                            else (img_list[0] if img_list else None)
                        )
                        if not src_bytes:
                            await bot.send_message(
                                owner_chat,
                                "⚠️ Не увидел фото. Нажмите «🎨 Студия картинок» → «✏️ Переделать моё фото» и пришлите фотографию.",
                                reply_markup=assistant_studio_keyboard(),
                            )
                            return
                        ir, _prompt, warn = await assistant_svc.generate_studio_image(
                            user_text or "Сделай фото аккуратнее и красивее, сохранив реальную геометрию",
                            source_image_bytes=src_bytes,
                        )
                        await bot.send_photo(
                            owner_chat,
                            BufferedInputFile(ir.image_bytes, filename="edited.jpg"),
                            caption=f"✏️ Готово! ({ir.model}, ~${ir.cost_usd:.2f})",
                            reply_markup=assistant_studio_keyboard(),
                        )
                        if warn:
                            await bot.send_message(
                                owner_chat, "⚠️ Оценочный расход бюджета превысил порог предупреждения."
                            )
                        return

                    # Document extraction (PDF natively via Responses API, DOCX/TXT/CSV/MD/JSON locally)
                    doc_name: str | None = None
                    doc_text: str | None = None
                    pdf_bytes: bytes | None = None
                    if msg_document:
                        doc = msg_document
                        doc_name = doc.file_name or "document"
                        if (doc.file_size or 0) > 15 * 1024 * 1024:
                            await bot.send_message(
                                owner_chat, "⚠️ Файл больше 15 МБ — пришлите документ поменьше."
                            )
                            return
                        config.ensure_dirs()
                        d_path = config.media_dir / f"as_doc_{uuid.uuid4().hex[:8]}"
                        try:
                            await bot.download(doc.file_id, destination=str(d_path))
                            doc_bytes = d_path.read_bytes()
                        finally:
                            try:
                                if d_path.exists():
                                    d_path.unlink()
                            except OSError:
                                pass
                        # If user sent an image as document (uncompressed), pass as Vision image
                        mime_l = (doc.mime_type or "").lower()
                        if mime_l.startswith("image/"):
                            img_list.append(doc_bytes)
                            doc_name = None
                        elif doc_name.lower().endswith(".pdf") or mime_l == "application/pdf":
                            pdf_bytes = doc_bytes
                        else:
                            doc_text = extract_document_text(doc_bytes, doc_name)

                    reply = await assistant_svc.handle_message(
                        user_text,
                        image_bytes_list=img_list or None,
                        doc_name=doc_name,
                        doc_text=doc_text,
                        pdf_bytes=pdf_bytes,
                    )
                    kb = assistant_reply_keyboard(reply.reply_id) if reply.reply_id else assistant_menu_keyboard()
                    await send_chunked_reply(owner_chat, reply.text, reply_markup=kb)
                    if reply.warning_triggered:
                        await bot.send_message(
                            owner_chat, "⚠️ Оценочный расход бюджета превысил порог предупреждения."
                        )
                except Exception as exc:
                    await bot.send_message(owner_chat, f"❌ Ошибка помощника: {exc}")

            await message.answer("⏳ Думаю…")
            spawn(_handle_assistant())
            return

        if msg_document and not (message.photo or message.video or message.voice or message.text):
            await message.answer(
                "📄 Разбор PDF/Word документов доступен в режиме «🎙 Личный помощник».",
                reply_markup=main_menu_keyboard(),
            )
            return

        mode_action, target_post_id, base_version_id = pending_input.pop(
            uid, ("initiative", None, None)
        )

        # R14: Synchronously suspend active approval & acquire SQLite lock BEFORE ANY await
        # (before bot.download() and before transcribe_voice()!) so scheduler cannot publish!
        pre_op_id: str | None = None
        if mode_action in ("revise", "attach_media") and target_post_id is not None:
            current_post = db.get_post(target_post_id)
            if not current_post:
                await message.answer(f"Пост #{target_post_id} не найден.")
                return
            if base_version_id is not None and current_post.active_version_id != base_version_id:
                await message.answer(
                    "⚠️ Версия поста изменилась до получения вашей правки. Откройте свежую карточку."
                )
                return
            candidate_op = f"inp-{uuid.uuid4().hex[:12]}"
            try:
                locked = db.start_operation(
                    target_post_id, candidate_op, f"input_{mode_action}", suspend_approval=True
                )
            except Exception as exc:
                await message.answer(f"❌ Нельзя изменить пост #{target_post_id}: {exc}")
                return
            if not locked:
                await message.answer("⏳ По этому посту уже выполняется другая операция.")
                return
            pre_op_id = candidate_op

        if mode_action == "attach_media" and target_post_id is not None:
            try:
                if not (message.photo or message.video):
                    await message.answer("Ожидалось фото или видео. Нажмите кнопку ещё раз.")
                    return
                config.ensure_dirs()
                if message.photo:
                    tg_id = message.photo[-1].file_id
                    mtype, ext = "photo", ".jpg"
                else:
                    assert message.video is not None
                    tg_id = message.video.file_id
                    mtype, ext = "video", ".mp4"
                fpath = config.media_dir / f"user_{target_post_id}_{uuid.uuid4().hex[:8]}{ext}"
                await bot.download(tg_id, destination=str(fpath))
                upd, ver, _m = service.attach_user_media(
                    uid,
                    target_post_id,
                    str(fpath),
                    mtype,
                    telegram_file_id=tg_id,
                    expected_base_version_id=base_version_id,
                )
                await send_post_preview(upd, ver)
            except Exception as exc:
                await bot.send_message(owner_chat, f"❌ Не удалось прикрепить медиа: {exc}")
            finally:
                if pre_op_id is not None:
                    db.finish_operation(target_post_id, pre_op_id)
            return

        async def _handle_text_or_voice() -> None:
            try:
                user_text = (message.text or message.caption or "").strip()
                if message.voice:
                    buf_path = config.media_dir / f"voice_{uuid.uuid4().hex[:8]}.ogg"
                    config.ensure_dirs()
                    try:
                        await bot.download(message.voice.file_id, destination=str(buf_path))
                        user_text = await service.transcribe_voice(
                            uid, buf_path.read_bytes(), post_id=target_post_id
                        )
                    finally:
                        try:
                            if buf_path.exists():
                                buf_path.unlink()
                        except OSError:
                            pass
                    await bot.send_message(owner_chat, f"🎤 Расшифровка:\n{user_text}")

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
                        uid,
                        target_post_id,
                        user_text,
                        expected_base_version_id=base_version_id,
                        existing_op_id=pre_op_id,
                    )
                    note = (
                        "📌 Сохранено как постоянное правило."
                        if scope == MemoryScope.GLOBAL
                        else "✏️ Применено только к этому посту."
                    )
                    await bot.send_message(owner_chat, note)
                    await send_post_preview(upd, ver)
                elif mode_action == "verdict_reply" and target_post_id is not None:
                    upd, ver, _warn = await service.complete_verdict_post(
                        uid, target_post_id, user_text
                    )
                    await send_post_preview(upd, ver)
                else:
                    upd, ver, _warn = await service.create_initiative_post(
                        uid, user_text, user_media=user_media
                    )
                    await send_post_preview(upd, ver)
            except Exception as exc:
                await bot.send_message(owner_chat, f"❌ Ошибка обработки: {exc}")
            finally:
                if pre_op_id is not None and target_post_id is not None:
                    db.finish_operation(target_post_id, pre_op_id)

        # R20: Guarantee SQLite lock release if ack message.answer() fails before background task starts!
        try:
            await message.answer("⏳ Принял, работаю…")
            spawn(_handle_text_or_voice())
        except Exception:
            if pre_op_id is not None and target_post_id is not None:
                db.finish_operation(target_post_id, pre_op_id)
            raise

    @router.message_reaction_count()
    async def on_reaction_count(event: types.MessageReactionCountUpdated) -> None:
        counts: dict[str, int] = {}
        for rc in event.reactions:
            key = getattr(rc.type, "emoji", None) or getattr(rc.type, "custom_emoji_id", "other")
            counts[str(key)] = int(rc.total_count)
        chat = event.chat
        ch_id = f"@{chat.username}" if getattr(chat, "username", None) else str(chat.id)
        publisher.record_reaction_count_update(int(event.message_id), counts, channel_id=ch_id)

    return router


async def scheduler_loop(
    config: EditorialConfig, publisher: ChannelPublisher, bot: Bot
) -> None:
    while True:
        try:
            report = await publisher.process_due_schedules()
            backup_path = publisher.maybe_run_periodic_backup()
            if backup_path is not None:
                logger.info("Periodic SQLite backup created: %s", backup_path)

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
                        f"⚠️ Пост #{pid} в статусе DELIVERY_UNKNOWN. Автоповтор запрещён — проверьте канал "
                        "и откройте карточку из очереди для ручной сверки.",
                    )
                for pid, err in report.get("errors", []):
                    await bot.send_message(
                        config.owner_tg_id,
                        f"⚠️ Ошибка плановой отправки поста #{pid}: {err}",
                    )
        except Exception:
            logger.exception("Scheduler loop tick failed")
        await asyncio.sleep(config.scheduler_poll_seconds)
