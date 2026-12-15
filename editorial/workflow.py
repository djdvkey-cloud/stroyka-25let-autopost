"""Editorial orchestration: 3 creation modes, edit-lock protection, multimodal photos, sources."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
import uuid

from .budget import BudgetGuard
from .config import EditorialConfig
from .db import EditorialDB
from .memory import EditorialMemory, extract_tags
from .models import (
    DeliveryMode,
    EditorialMode,
    MediaRecord,
    MemoryScope,
    PROTECTED_STATUSES,
    PostRecord,
    PostStatus,
    PostVersionRecord,
    TELEGRAM_MESSAGE_LIMIT,
    classify_delivery_mode,
)
from .providers import (
    ConfirmedNoChargeError,
    ImageProvider,
    SearchProvider,
    SpeechProvider,
    TextProvider,
    VisionProvider,
    strip_inline_citations,
)


class PermissionDeniedError(PermissionError):
    """Raised when a non-owner Telegram user attempts an author-only action."""


class OperationBusyError(RuntimeError):
    """Raised when another background operation is already running on the same post."""


class ContentTooLongError(ValueError):
    """Raised when trying to approve a post exceeding Telegram's 4096-character limit."""


class EditorialService:
    """Pure Python orchestration over Responses/Images/Transcribe APIs.

    NOTE: This service intentionally has NO reference to ChannelPublisher or Telegram
    sending APIs — LLMs cannot publish directly by architecture.
    """

    def __init__(
        self,
        *,
        config: EditorialConfig,
        db: EditorialDB,
        memory: EditorialMemory,
        budget: BudgetGuard,
        text_provider: TextProvider,
        image_provider: ImageProvider,
        vision_provider: VisionProvider,
        speech_provider: SpeechProvider,
        search_provider: SearchProvider,
        gemini_image_provider: ImageProvider | None = None,
    ):
        self.config = config
        self.db = db
        self.memory = memory
        self.budget = budget
        self.text_provider = text_provider
        self.image_provider = image_provider
        self.vision_provider = vision_provider
        self.speech_provider = speech_provider
        self.search_provider = search_provider
        self.gemini_image_provider = gemini_image_provider
        self._post_locks: dict[int, asyncio.Lock] = {}

    def _lock_for(self, post_id: int) -> asyncio.Lock:
        lock = self._post_locks.get(post_id)
        if lock is None:
            lock = asyncio.Lock()
            self._post_locks[post_id] = lock
        return lock

    def _require_owner(self, actor_tg_id: int) -> None:
        if self.config.owner_tg_id <= 0 or actor_tg_id != self.config.owner_tg_id:
            raise PermissionDeniedError("Только владелец канала может выполнять это действие.")

    def next_publish_slot(self, after: datetime | None = None) -> str:
        """Compute next free Tuesday/Friday 19:00 slot in configured timezone (ISO-8601)."""
        tz = self.config.tz
        now = (after or datetime.now(tz)).astimezone(tz)
        taken = {
            p.scheduled_at
            for p in self.db.list_posts(statuses=[str(PostStatus.SCHEDULED)], limit=50)
            if p.scheduled_at
        }
        candidate_day = now.date()
        for day_offset in range(0, 45):
            day = candidate_day + timedelta(days=day_offset)
            if day.weekday() not in self.config.publish_weekdays:
                continue
            slot_dt = datetime(
                day.year,
                day.month,
                day.day,
                self.config.publish_hour,
                self.config.publish_minute,
                tzinfo=tz,
            )
            if slot_dt <= now + timedelta(minutes=5):
                continue
            iso = slot_dt.isoformat()
            if iso not in taken:
                return iso
        fallback = (now + timedelta(days=1)).replace(
            hour=self.config.publish_hour,
            minute=self.config.publish_minute,
            second=0,
            microsecond=0,
        )
        return fallback.isoformat()

    async def _run_paid_text(
        self,
        *,
        kind: str,
        post_id: int | None,
        system_prompt: str,
        user_prompt: str,
        use_search: bool = False,
        image_bytes_list: list[bytes] | None = None,
    ) -> tuple[str, float, bool, list[str]]:
        model = self.config.openai_text_model
        reservation = await self.budget.reserve(
            kind="search" if use_search else kind,
            provider="openai",
            model=model,
            post_id=post_id,
        )
        try:
            if use_search:
                res = await self.search_provider.research(system_prompt, user_prompt)
            elif image_bytes_list:
                res = await self.text_provider.generate(
                    system_prompt, user_prompt, image_bytes_list=image_bytes_list
                )
            else:
                res = await self.text_provider.generate(system_prompt, user_prompt)
            self.budget.settle(
                reservation.operation_id,
                actual_usd=res.cost_usd,
                input_tokens=res.input_tokens,
                output_tokens=res.output_tokens,
                is_estimated=res.is_estimated,
            )
            sources = list(res.sources or [])
            if post_id is not None and sources:
                for src in sources:
                    self.memory.add_source(src, post_id=post_id)
            clean_text = strip_inline_citations(res.text)
            return clean_text, res.cost_usd, reservation.warning_triggered, sources
        except ConfirmedNoChargeError as exc:
            self.budget.fail_no_charge(reservation.operation_id, str(exc))
            raise
        except Exception as exc:
            # R09: Network timeout / 5xx / unknown error keeps conservative reserve!
            self.budget.mark_unknown(reservation.operation_id, f"{type(exc).__name__}: {exc}")
            raise

    async def transcribe_voice(
        self, actor_tg_id: int, audio_bytes: bytes, post_id: int | None = None
    ) -> str:
        self._require_owner(actor_tg_id)
        reservation = await self.budget.reserve(
            kind="stt",
            provider="openai",
            model=self.config.openai_stt_model,
            post_id=post_id,
        )
        try:
            res = await self.speech_provider.transcribe(audio_bytes)
            self.budget.settle(
                reservation.operation_id, actual_usd=res.cost_usd, is_estimated=res.is_estimated
            )
            return res.text
        except ConfirmedNoChargeError as exc:
            self.budget.fail_no_charge(reservation.operation_id, str(exc))
            raise
        except Exception as exc:
            self.budget.mark_unknown(reservation.operation_id, f"{type(exc).__name__}: {exc}")
            raise

    # ---- Strict second-pass editor ("Злой редактор") ----

    async def _polish_with_strict_editor(
        self,
        post_id: int,
        draft_text: str,
        *,
        allow_personal_facts: bool,
    ) -> tuple[str, bool]:
        """Second-pass Astra editor that strips AI clichés and tightens rhythm to author's voice."""
        if not self.config.enable_strict_editor or len((draft_text or "").strip()) < 80:
            return draft_text, False
        ctx = self.memory.build_prompt_context(post_id=post_id)
        personal_guard = (
            "Сохрани все факты из комментария автора, НЕ придумывай новых фактов биографии."
            if allow_personal_facts
            else "Это автономный пост БЕЗ комментария автора: категорически запрещено приписывать автору "
            "выдуманный личный опыт, объекты или даты."
        )
        system_prompt = (
            "Ты жёсткий, требовательный главный редактор канала «25 лет стройки».\n"
            "Перед тобой черновик поста. Убери из него весь «нейросетевой привкус»:\n"
            "1. Вырежи воду, банальные обобщения, канцелярщину и учебные заходы "
            "(«Практический вывод простой:», «Главный вывод:», «Важно помнить, что…», «Не секрет, что…»).\n"
            "2. Сохрани всю инженерную точность, конкретные цифры и реальные факты. "
            f"{personal_guard}\n"
            "3. Подгони ритм под эталонные посты автора: сильная первая строка, короткие живые абзацы "
            "(иногда в одно ударное предложение), спокойная уверенность практика без пафоса.\n"
            "4. Если вопрос в конце звучит вымученно или дежурно — безжалостно удали его, оставь сильную точку.\n"
            "5. Верни ТОЛЬКО итоговый чистый текст поста (1200–1900 символов) с финальной строкой хештегов с 🔩, "
            "без ссылок, без URL и без своих комментариев.\n\n"
            + ctx
        )
        user_prompt = f"Отредактируй этот черновик до уровня лучшего авторского поста:\n\n{draft_text}"
        polished, _cost, warn, _sources = await self._run_paid_text(
            kind="text",
            post_id=post_id,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            use_search=False,
        )
        return (polished or draft_text), warn

    # ---- Mode A: Autonomous editorial (with 3-topic selector) ----

    async def propose_topic_options(
        self, actor_tg_id: int
    ) -> tuple[list[tuple[str, str]], bool]:
        """Suggest 3 concrete, diverse topic options for owner to pick with one tap."""
        self._require_owner(actor_tg_id)
        ctx = self.memory.build_prompt_context()
        system_prompt = (
            "Ты главный редактор канала «25 лет стройки». Предложи ровно 3 сильные, конкретные и РАЗНЫЕ "
            "темы для следующего выпуска с учётом архива и незавершённых линий канала (не повторяй архивные темы!):\n"
            "1) Актуальный инженерный спор / частая дорогая ошибка на стыке стройплощадки и проекта КР в РФ;\n"
            "2) Тема из связки «опыт стройки + Revit + ИИ» (развитие линии поста #25);\n"
            "3) Практический разбор узла, приёмки работ, управления стройкой или этапа рубрики #МойДом.\n"
            "Ориентируйся на практику РФ (СП, ГОСТ). Без ссылок и URL.\n"
            "Формат ответа СТРОГО 3 строки:\n"
            "ТЕМА 1: <короткий цепляющий заголовок до 55 симв.> | <1 короткая фраза, в чём острый угол>\n"
            "ТЕМА 2: <короткий цепляющий заголовок до 55 симв.> | <1 короткая фраза, в чём острый угол>\n"
            "ТЕМА 3: <короткий цепляющий заголовок до 55 симв.> | <1 короткая фраза, в чём острый угол>\n\n"
            + ctx
        )
        user_prompt = "Предложи 3 лучшие свежие темы на выбор владельца канала."
        raw, _cost, warn, _sources = await self._run_paid_text(
            kind="text",
            post_id=None,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            use_search=True,
        )
        options: list[tuple[str, str]] = []
        for line in raw.splitlines():
            clean = line.strip()
            if not clean:
                continue
            upper = clean.upper()
            if upper.startswith("ТЕМА") and ":" in clean:
                payload = clean.split(":", 1)[1].strip()
                if "|" in payload:
                    title, angle = payload.split("|", 1)
                    options.append((title.strip()[:65], angle.strip()[:140]))
                elif payload:
                    options.append((payload[:65], ""))
        if not options:
            options = [
                ("Связка опыта стройки, Revit и ИИ на реальной задаче", "Продолжение линии поста #25"),
                ("Тихая ошибка на стыке КР и инженерных сетей", "Что всплывает только после заливки"),
                ("Приёмка монолита: на что смотреть до миксера", "Практический разбор узлов"),
            ]
        return options[:3], warn

    async def create_autonomous_post(
        self,
        actor_tg_id: int,
        topic_hint: str | None = None,
        target_channel: str | None = None,
    ) -> tuple[PostRecord, PostVersionRecord, bool]:
        self._require_owner(actor_tg_id)
        topic = (topic_hint or "Автономная тема редакции").strip()
        post = self.db.create_post(
            topic=topic,
            mode=str(EditorialMode.AUTONOMOUS),
            status=str(PostStatus.DRAFT),
            target_channel=target_channel or self.config.channel_id,
        )
        op_id = f"auto-{uuid.uuid4().hex[:12]}"
        if not self.db.start_operation(post.id, op_id, "autonomous_draft"):
            raise OperationBusyError("Операция уже выполняется для этого поста.")
        try:
            ctx = self.memory.build_prompt_context(post_id=post.id)
            system_prompt = (
                "Ты главный редактор авторского Telegram-канала «25 лет стройки».\n"
                "РЕЖИМ: Автономная редакция (без нового комментария автора).\n"
                "ЗАПРЕЩЕНО придумывать личный опыт, вымышленные объекты, даты и позицию автора. "
                "Пиши честный, содержательный инженерно-аналитический разбор по теме.\n"
                "Ориентируйся на российские строительные нормы (СП, ГОСТ) и практику РФ. "
                "КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО вставлять в текст поста ссылки, URL, названия сайтов, "
                "markdown-цитаты и ссылки на иностранные PDF-документы.\n\n"
                + ctx
            )
            user_prompt = (
                f"Подготовь готовый пост для канала «25 лет стройки».\n"
                f"Ориентир темы: {topic}.\n"
                "Ориентируйся на длину 1200–1850 символов (не более 3800 символов), короткие живые абзацы "
                "в ритме эталонных постов автора, без учебных штампов («Практический вывод простой: …») "
                "и без искусственных списков. Вопрос читателям в конце добавляй только если он реально уместен, "
                "не в каждый пост. В финале 2–3 уместных хештега с 🔩. Без ссылок и URL."
            )
            draft_text, _cost, warn, _sources = await self._run_paid_text(
                kind="text",
                post_id=post.id,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                use_search=True,
            )
            draft_text, warn2 = await self._polish_with_strict_editor(
                post.id, draft_text, allow_personal_facts=False
            )
            warn = warn or warn2
            if not topic_hint:
                first_line = next((ln.strip() for ln in draft_text.splitlines() if ln.strip()), "")
                if first_line:
                    self.db.update_post_topic(post.id, first_line[:72])
            version = self.db.create_version(
                post_id=post.id,
                text=draft_text,
                media_ids=[],
                mode=str(EditorialMode.AUTONOMOUS),
                prompt_used=user_prompt,
                new_status=str(PostStatus.AWAITING_APPROVAL),
            )
            updated = self.db.get_post(post.id)
            assert updated is not None
            return updated, version, warn
        except Exception as exc:
            self.db.update_post_status(post.id, str(PostStatus.FAILED), delivery_error=str(exc))
            raise
        finally:
            self.db.finish_operation(post.id, op_id)

    # ---- Mode B: Expert Verdict (15-sec voice) ----

    async def propose_verdict_topic(
        self, actor_tg_id: int, topic_hint: str | None = None
    ) -> tuple[PostRecord, str, bool]:
        self._require_owner(actor_tg_id)
        ctx = self.memory.build_prompt_context()
        system_prompt = (
            "Ты редактор канала «25 лет стройки». Предложи 1 острую, живую тему и ровно 1 короткий "
            "вопрос автору на 15 секунд голосового ответа. Не повторяй архивные темы. "
            "Ориентируйся на практику строительства в РФ (СП, ГОСТ). Без ссылок и URL.\n"
            "Формат ответа строго в 2 строки:\n"
            "ТЕМА: <короткий заголовок>\n"
            "ВОПРОС: <один точный вопрос практику>\n\n"
            + ctx
        )
        user_prompt = (
            f"Подбери тему и вопрос. Подсказка: {topic_hint}"
            if topic_hint
            else "Подбери лучшую тему для ближайшего выпуска с учётом незавершённых линий канала."
        )
        raw, _cost, warn, sources = await self._run_paid_text(
            kind="text",
            post_id=None,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            use_search=True,
        )
        topic = topic_hint or "Инженерный разбор"
        question = raw
        for line in raw.splitlines():
            if line.upper().startswith("ТЕМА:"):
                topic = line.split(":", 1)[1].strip() or topic
            elif line.upper().startswith("ВОПРОС:"):
                question = line.split(":", 1)[1].strip() or question
        post = self.db.create_post(
            topic=topic,
            mode=str(EditorialMode.VERDICT),
            status=str(PostStatus.IDEA),
            target_channel=self.config.channel_id,
            verdict_question=question,
        )
        for src in sources:
            self.memory.add_source(src, post_id=post.id)
        return post, question, warn

    async def complete_verdict_post(
        self,
        actor_tg_id: int,
        post_id: int,
        author_comment: str | None = None,
    ) -> tuple[PostRecord, PostVersionRecord, bool]:
        """Turn author's 15-sec verdict into a post; if no comment, build neutral analytical fallback."""
        self._require_owner(actor_tg_id)
        post = self.db.get_post(post_id)
        if not post:
            raise ValueError(f"Post {post_id} not found")

        async with self._lock_for(post_id):
            op_id = f"verdict-{uuid.uuid4().hex[:12]}"
            if not self.db.start_operation(
                post_id, op_id, "verdict_draft", suspend_approval=True
            ):
                raise OperationBusyError("Операция уже выполняется для этого поста.")
            try:
                base_vid = post.active_version_id
                if author_comment and author_comment.strip():
                    self.memory.add_author_note(author_comment.strip(), post_id=post_id)
                    mode_note = (
                        "РЕЖИМ: Экспертный вердикт. Опирайся строго на комментарий автора ниже; "
                        "не придумывай фактов, которых нет в комментарии и базе подтверждённых фактов."
                    )
                    user_prompt = (
                        f"Тема: {post.topic}\n"
                        f"Вопрос: {post.verdict_question or '-'}\n"
                        f"Комментарий автора: {author_comment.strip()}\n"
                        "Напиши готовый пост в стиле канала (1200–1850 символов)."
                    )
                else:
                    mode_note = (
                        "РЕЖИМ: Автономный резерв без ответа автора. "
                        "ЗАПРЕЩЕНО придумывать личный опыт, факты биографии и позицию автора. "
                        "Сделай нейтральный, полезный аналитический разбор."
                    )
                    user_prompt = (
                        f"Тема: {post.topic}\n"
                        "Автор не оставил комментарий — напиши нейтральную аналитическую версию "
                        "в спокойном инженерном стиле без выдуманного личного опыта."
                    )
                ctx = self.memory.build_prompt_context(post_id=post_id)
                text, _cost, warn, _sources = await self._run_paid_text(
                    kind="text",
                    post_id=post_id,
                    system_prompt=f"{mode_note}\n\n{ctx}",
                    user_prompt=user_prompt,
                    use_search=False,
                )
                text, warn2 = await self._polish_with_strict_editor(
                    post_id, text, allow_personal_facts=bool(author_comment and author_comment.strip())
                )
                warn = warn or warn2
                version = self.db.create_version(
                    post_id=post_id,
                    text=text,
                    media_ids=[],
                    mode=str(EditorialMode.VERDICT),
                    prompt_used=user_prompt,
                    new_status=str(PostStatus.AWAITING_APPROVAL),
                    expected_base_version_id=base_vid,
                )
                updated = self.db.get_post(post_id)
                assert updated is not None
                return updated, version, warn
            finally:
                self.db.finish_operation(post_id, op_id)

    # ---- Mode C: Author Initiative (supports photo without caption via multimodal input - R10!) ----

    async def create_initiative_post(
        self,
        actor_tg_id: int,
        raw_input: str,
        user_media: list[tuple[str, str, str | None]] | None = None,
        target_channel: str | None = None,
    ) -> tuple[PostRecord, PostVersionRecord, bool]:
        """Author sends voice/text/photo/video/link -> polished draft; photos are visually analyzed."""
        self._require_owner(actor_tg_id)
        cleaned_input = (raw_input or "").strip()
        topic = (
            cleaned_input.splitlines()[0][:80]
            if cleaned_input
            else ("Фото-заметка автора" if user_media else "Авторская заметка")
        )
        post = self.db.create_post(
            topic=topic,
            mode=str(EditorialMode.INITIATIVE),
            status=str(PostStatus.DRAFT),
            target_channel=target_channel or self.config.channel_id,
        )
        media_ids: list[int] = []
        photo_bytes_for_model: list[bytes] = []
        for file_path, media_type, tg_file_id in user_media or []:
            src = "user_video" if media_type == "video" else "user_photo"
            m = self.db.add_media(
                post_id=post.id,
                file_path=file_path,
                media_type=media_type,
                source_type=src,
                telegram_file_id=tg_file_id,
            )
            media_ids.append(m.id)
            if media_type == "photo":
                p = Path(file_path)
                if p.is_file():
                    photo_bytes_for_model.append(p.read_bytes())

        if cleaned_input:
            self.memory.add_author_note(cleaned_input, post_id=post.id)

        op_id = f"init-{uuid.uuid4().hex[:12]}"
        if not self.db.start_operation(post.id, op_id, "initiative_draft"):
            raise OperationBusyError("Операция уже выполняется для этого поста.")
        try:
            ctx = self.memory.build_prompt_context(post_id=post.id)
            system_prompt = (
                "Ты литературный редактор канала «25 лет стройки».\n"
                "РЕЖИМ: Авторская инициатива. Преврати сырую заметку и/или приложенные фото автора "
                "в цельный пост, сохранив реальные факты и интонацию автора. "
                "Если автор прислал фото без подписи — внимательно проанализируй изображение, "
                "опиши только видимые инженерные/строительные детали и не выдумывай скрытых фактов или дат.\n\n"
                + ctx
            )
            if cleaned_input:
                user_prompt = f"Исходная заметка автора:\n{cleaned_input}\n\nСобери готовый пост."
            else:
                user_prompt = (
                    "Автор прислал фотографию без текстового комментария. "
                    "Проанализируй приложенное фото и подготовь аккуратный черновик поста "
                    "по видимым строительным деталям (без выдуманных фактов биографии)."
                )
            draft_text, _cost, warn, _sources = await self._run_paid_text(
                kind="text",
                post_id=post.id,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                use_search=False,
                image_bytes_list=photo_bytes_for_model or None,
            )
            draft_text, warn2 = await self._polish_with_strict_editor(
                post.id, draft_text, allow_personal_facts=True
            )
            warn = warn or warn2
            version = self.db.create_version(
                post_id=post.id,
                text=draft_text,
                media_ids=media_ids,
                mode=str(EditorialMode.INITIATIVE),
                prompt_used=user_prompt,
                new_status=str(PostStatus.AWAITING_APPROVAL),
            )
            updated = self.db.get_post(post.id)
            assert updated is not None
            return updated, version, warn
        finally:
            self.db.finish_operation(post.id, op_id)

    # ---- Revisions & Author Media (immediately suspend prior approval - R05!) ----

    async def revise_post_text(
        self,
        actor_tg_id: int,
        post_id: int,
        instruction: str,
        *,
        expected_base_version_id: int | None = None,
        existing_op_id: str | None = None,
    ) -> tuple[PostRecord, PostVersionRecord, MemoryScope, bool]:
        """Suspend active approval immediately, revise text, verify base version, save new version."""
        self._require_owner(actor_tg_id)
        async with self._lock_for(post_id):
            post = self.db.get_post(post_id)
            if not post:
                raise ValueError(f"Post {post_id} not found")
            if PostStatus(post.status) in PROTECTED_STATUSES:
                raise ValueError(f"PROTECTED_STATE:{post.status}")
            current = self.db.get_active_version(post_id)
            if not current:
                raise ValueError("У поста ещё нет текста для правки.")
            if expected_base_version_id is not None and current.id != expected_base_version_id:
                raise ValueError("BASE_VERSION_CHANGED")

            owns_lock = existing_op_id is None
            op_id = existing_op_id or f"rev-{uuid.uuid4().hex[:12]}"
            if owns_lock:
                # R05: Immediately suspend existing approval & lock post inside SQLite transaction!
                if not self.db.start_operation(
                    post_id, op_id, "revise_text", suspend_approval=True
                ):
                    raise OperationBusyError("Операция уже выполняется для этого поста.")
            try:
                scope, _mem_id = self.memory.record_author_instruction(instruction, post_id=post_id)
                ctx = self.memory.build_prompt_context(post_id=post_id)
                system_prompt = (
                    "Ты редактор канала «25 лет стройки». Внеси правку автора в текущий текст, "
                    "сохранив факты и стиль канала.\n\n" + ctx
                )
                user_prompt = (
                    f"Текущая версия текста:\n{current.text}\n\n"
                    f"Правка автора: {instruction.strip()}\n\n"
                    "Верни только обновлённый полный текст поста."
                )
                revised, _cost, warn, _sources = await self._run_paid_text(
                    kind="text",
                    post_id=post_id,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    use_search=False,
                )
                new_v = self.db.create_version(
                    post_id=post_id,
                    text=revised,
                    media_ids=list(current.media_ids),
                    mode=post.mode,
                    prompt_used=instruction,
                    new_status=str(PostStatus.AWAITING_APPROVAL),
                    expected_base_version_id=current.id,
                )
                updated = self.db.get_post(post_id)
                assert updated is not None
                return updated, new_v, scope, warn
            finally:
                if owns_lock:
                    self.db.finish_operation(post_id, op_id)

    def attach_user_media(
        self,
        actor_tg_id: int,
        post_id: int,
        file_path: str,
        media_type: str,
        telegram_file_id: str | None = None,
        replace_existing: bool = False,
        expected_base_version_id: int | None = None,
    ) -> tuple[PostRecord, PostVersionRecord, MediaRecord]:
        """Attach user photo/video (free of API cost, works even at $15 budget cap!)."""
        self._require_owner(actor_tg_id)
        post = self.db.get_post(post_id)
        current = self.db.get_active_version(post_id) if post else None
        if not post or not current:
            raise ValueError(f"Post {post_id} has no active version")
        if PostStatus(post.status) in PROTECTED_STATUSES:
            raise ValueError(f"PROTECTED_STATE:{post.status}")
        if expected_base_version_id is not None and current.id != expected_base_version_id:
            raise ValueError("BASE_VERSION_CHANGED")
        src = "user_video" if media_type == "video" else "user_photo"
        media = self.db.add_media(
            post_id=post_id,
            file_path=file_path,
            media_type=media_type,
            source_type=src,
            telegram_file_id=telegram_file_id,
        )
        new_media_ids = [media.id] if replace_existing else [*current.media_ids, media.id]
        new_v = self.db.create_version(
            post_id=post_id,
            text=current.text,
            media_ids=new_media_ids,
            mode=post.mode,
            prompt_used="attach_user_media",
            new_status=str(PostStatus.AWAITING_APPROVAL),
            expected_base_version_id=current.id,
        )
        updated = self.db.get_post(post_id)
        assert updated is not None
        return updated, new_v, media

    # ---- Image generation with Vision review loop (max 2 auto attempts, Flare default) ----

    async def generate_illustration(
        self,
        actor_tg_id: int,
        post_id: int,
        *,
        high_quality: bool = False,
        extra_instruction: str | None = None,
        provider_name: str = "openai",
    ) -> tuple[PostRecord, PostVersionRecord, MediaRecord, list[str], bool]:
        self._require_owner(actor_tg_id)
        use_gemini = provider_name == "gemini"
        if use_gemini and (self.gemini_image_provider is None or not self.config.gemini_api_key):
            raise ValueError("GEMINI_API_KEY не настроен для прямой генерации Nano Banana.")
        async with self._lock_for(post_id):
            post = self.db.get_post(post_id)
            current = self.db.get_active_version(post_id) if post else None
            if not post or not current:
                raise ValueError(f"Post {post_id} has no active version")
            if PostStatus(post.status) in PROTECTED_STATUSES:
                raise ValueError(f"PROTECTED_STATE:{post.status}")

            op_id = f"img-{uuid.uuid4().hex[:12]}"
            if not self.db.start_operation(
                post_id, op_id, "generate_image", suspend_approval=True
            ):
                raise OperationBusyError("Операция уже выполняется для этого поста.")
            try:
                prompt_sys = (
                    "Ты фоторедактор строительного канала. Составь один детальный промпт на "
                    "английском для фотореалистичной иллюстрации без текста/надписей на кадре. "
                    "Строгая строительная достоверность (российская стройка/инженерия, реальная "
                    "опалубка/арматура/СИЗ). Не выдавай иллюстрацию за архивное фото."
                )
                prompt_user = f"Текст поста:\n{current.text}"
                if extra_instruction:
                    prompt_user += f"\nПожелание автора к изображению: {extra_instruction}"
                img_prompt, _c, warn, _sources = await self._run_paid_text(
                    kind="text",
                    post_id=post_id,
                    system_prompt=prompt_sys,
                    user_prompt=prompt_user,
                    use_search=False,
                )

                max_attempts = max(1, self.config.max_auto_image_attempts)
                chosen_bytes: bytes | None = None
                active_img_provider = self.gemini_image_provider if use_gemini else self.image_provider
                assert active_img_provider is not None
                chosen_model = (
                    self.config.gemini_image_model
                    if use_gemini
                    else (
                        self.config.openai_image_model_hq
                        if high_quality
                        else self.config.openai_image_model_default
                    )
                )
                billing_provider = "gemini" if use_gemini else "openai"
                chosen_prompt = img_prompt
                chosen_verdict = ""
                issues: list[str] = []
                last_img_cost = 0.0

                for attempt in range(1, max_attempts + 1):
                    img_resv = await self.budget.reserve(
                        kind="image",
                        provider=billing_provider,
                        model=chosen_model,
                        post_id=post_id,
                    )
                    warn = warn or img_resv.warning_triggered
                    try:
                        img_res = await active_img_provider.generate_image(
                            chosen_prompt, high_quality=high_quality
                        )
                        self.budget.settle(
                            img_resv.operation_id,
                            actual_usd=img_res.cost_usd,
                            is_estimated=img_res.is_estimated,
                        )
                        last_img_cost = img_res.cost_usd
                    except ConfirmedNoChargeError as exc:
                        self.budget.fail_no_charge(img_resv.operation_id, str(exc))
                        raise
                    except Exception as exc:
                        self.budget.mark_unknown(
                            img_resv.operation_id, f"{type(exc).__name__}: {exc}"
                        )
                        raise

                    chosen_bytes = img_res.image_bytes
                    chosen_model = img_res.model

                    vis_resv = await self.budget.reserve(
                        kind="vision",
                        provider="openai",
                        model=self.config.openai_vision_model,
                        post_id=post_id,
                    )
                    warn = warn or vis_resv.warning_triggered
                    try:
                        vis_res = await self.vision_provider.inspect_image(
                            chosen_bytes, current.text, chosen_prompt
                        )
                        self.budget.settle(
                            vis_resv.operation_id,
                            actual_usd=vis_res.cost_usd,
                            input_tokens=vis_res.input_tokens,
                            output_tokens=vis_res.output_tokens,
                            is_estimated=vis_res.is_estimated,
                        )
                    except ConfirmedNoChargeError as exc:
                        self.budget.fail_no_charge(vis_resv.operation_id, str(exc))
                        raise
                    except Exception as exc:
                        self.budget.mark_unknown(
                            vis_resv.operation_id, f"{type(exc).__name__}: {exc}"
                        )
                        raise

                    issues = vis_res.issues
                    chosen_verdict = (
                        "OK" if vis_res.approved else "; ".join(vis_res.issues) or "Needs review"
                    )
                    if vis_res.approved:
                        break
                    if attempt < max_attempts and vis_res.improved_prompt:
                        chosen_prompt = vis_res.improved_prompt

                assert chosen_bytes is not None
                self.config.ensure_dirs()
                ext = ".png" if chosen_bytes.startswith(b"\x89PNG") else ".jpg"
                fname = f"post_{post_id}_v{current.version_no + 1}_{uuid.uuid4().hex[:8]}{ext}"
                fpath = self.config.media_dir / fname
                fpath.write_bytes(chosen_bytes)

                media = self.db.add_media(
                    post_id=post_id,
                    file_path=str(fpath),
                    media_type="photo",
                    source_type="gemini" if use_gemini else "openai",
                    prompt=chosen_prompt,
                    vision_verdict=chosen_verdict,
                    model_used=chosen_model,
                    cost_usd=last_img_cost,
                )
                new_v = self.db.create_version(
                    post_id=post_id,
                    text=current.text,
                    media_ids=[media.id],
                    mode=post.mode,
                    prompt_used=chosen_prompt,
                    new_status=str(PostStatus.AWAITING_APPROVAL),
                    expected_base_version_id=current.id,
                )
                updated = self.db.get_post(post_id)
                assert updated is not None
                return updated, new_v, media, issues, warn
            finally:
                self.db.finish_operation(post_id, op_id)

    # ---- Nano Banana & Google Flow prompt preparation ----

    async def prepare_external_visual_brief(
        self, actor_tg_id: int, post_id: int, target: str
    ) -> tuple[str, bool]:
        """Generate ready-to-paste Nano Banana image prompt or Google Flow video scenario."""
        self._require_owner(actor_tg_id)
        current = self.db.get_active_version(post_id)
        if not current:
            raise ValueError(f"Post {post_id} has no active version")
        if target == "nano_banana":
            sys_p = (
                "Подготовь готовое ТЗ-промпт для генерации изображения в Google Nano Banana "
                "(формат 4:3 или 16:9, фотореализм, строительная достоверность, освещение, "
                "композиция, без текста на картинке). Дай промпт на английском и 2 строки пояснения на русском."
            )
        elif target == "google_flow":
            sys_p = (
                "Подготовь короткий готовый сценарий ролика (8–10 секунд) для Google Flow: "
                "кадр 1, движение камеры, свет, строительные детали, без лишнего текста в кадре, "
                "плюс готовый промпт на английском для вставки в Flow."
            )
        else:
            raise ValueError(f"Unsupported external visual target: {target}")
        brief, _cost, warn, _sources = await self._run_paid_text(
            kind="text",
            post_id=post_id,
            system_prompt=sys_p,
            user_prompt=f"Текст публикации:\n{current.text}",
            use_search=False,
        )
        return brief, warn

    # ---- Approval, Rejection & Manual Reconciliation of DELIVERY_UNKNOWN ----

    def approve_post(
        self,
        actor_tg_id: int,
        post_id: int,
        version_id: int,
        *,
        scheduled_at: str | None = None,
        target_channel: str | None = None,
        allow_reschedule: bool = False,
    ) -> tuple[PostRecord, PostVersionRecord]:
        self._require_owner(actor_tg_id)
        # R13: Do not create production approvals/schedules while main channel publish is disabled.
        if not self.config.allow_main_channel_publish:
            raise PermissionDeniedError(
                "Утверждение и постановка в боевую очередь отключены (ALLOW_MAIN_CHANNEL_PUBLISH=false)."
            )
        version = self.db.get_version(version_id)
        if not version or version.post_id != post_id:
            raise ValueError("VERSION_NOT_FOUND")
        media = self.db.get_media_ordered(version.media_ids)
        delivery = classify_delivery_mode(version.text, [m.media_type for m in media])
        if delivery == DeliveryMode.TOO_LONG:
            raise ContentTooLongError(
                f"Текст поста содержит {len(version.text)} символов (лимит Telegram {TELEGRAM_MESSAGE_LIMIT}). "
                "Перед утверждением разделите текст или сократите его."
            )
        channel = target_channel or self.config.channel_id
        return self.db.approve_version(
            post_id=post_id,
            version_id=version_id,
            owner_tg_id=actor_tg_id,
            scheduled_at=scheduled_at,
            target_channel=channel,
            allow_reschedule=allow_reschedule,
        )

    def reject_post(
        self, actor_tg_id: int, post_id: int, reason: str | None = None
    ) -> PostRecord:
        self._require_owner(actor_tg_id)
        post = self.db.get_post(post_id)
        if not post:
            raise ValueError(f"Post {post_id} not found")
        if PostStatus(post.status) in PROTECTED_STATUSES:
            raise ValueError(f"PROTECTED_STATE:{post.status}")
        updated = self.db.update_post_status(
            post_id, str(PostStatus.REJECTED), delivery_error=reason, clear_schedule=True
        )
        if reason and reason.strip():
            self.memory.record_author_instruction(f"Отклонено: {reason.strip()}", post_id=post_id)
        return updated

    def resolve_delivery_unknown(
        self,
        actor_tg_id: int,
        post_id: int,
        *,
        delivered: bool,
        note: str | None = None,
        expected_attempt_id: str | None = None,
        require_attempt_match: bool = False,
        clear_partial_media: bool = False,
    ) -> PostRecord:
        """Explicit owner-only reconciliation after manual check of Telegram channel (R02, R15, R16, R21)."""
        self._require_owner(actor_tg_id)
        ver = self.db.get_active_version(post_id)
        tags = extract_tags(ver.text) if ver else []
        return self.db.resolve_delivery_unknown(
            post_id,
            delivered=delivered,
            note=note,
            tags=tags,
            expected_attempt_id=expected_attempt_id,
            require_attempt_match=require_attempt_match,
            clear_partial_media=clear_partial_media,
        )
