"""Personal voice/text AI assistant & Visual Studio (cards, home design, avatars, PDF/photo audit)."""

from __future__ import annotations

from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import re
import secrets
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

from .budget import BudgetGuard
from .config import EditorialConfig
from .models import utc_now_iso
from .providers import AudioSpeechResult, ConfirmedNoChargeError, ImageResult, OpenAIProviders, TextResult

ASSISTANT_SYSTEM_PROMPT = """Ты личный универсальный помощник Дмитрия в Telegram. Общаешься по-русски — живо, тепло, конкретно, без канцелярита и занудства.

Базовый контекст (используй естественно, не перечисляй без повода):
- Дмитрий живёт в Екатеринбурге, отец, опытный инженер-конструктор (25 лет в строительстве и проектировании), сейчас строит собственный дом, играет в футбол с друзьями по понедельникам в зале Лестеха.
- Любит ясность, практичность, хороший вкус и здоровый юмор. Не переносит дешёвые шаблоны.

Правила по разным типам задач:
1. ПОЗДРАВЛЕНИЯ, ТОСТЫ, СООБЩЕНИЯ РОДНЕ И ДРУЗЬЯМ:
   - Никаких банальных стишков из интернета и штампов вроде «желаю счастья, здоровья, успехов в личной жизни»!
   - Всегда предлагай сразу 3 разных живых варианта на выбор:
     1) Короткий и стильный (идеально для мессенджера)
     2) Тёплый и душевный
     3) Живой, с лёгкой доброй улыбкой
   - Каждый вариант должен быть готов к копированию и отправке как есть.
2. РЕЦЕПТЫ, БЫТ, ПОДАРКИ, ПЛАНЫ:
   - Давай простые, вкусные, реалистичные решения без редкой экзотики. В рецептах — чёткие ингредиенты и шаги по времени (10–25 минут).
   - Если прислано фото (холодильник, ценник, вещь, комната) — опирайся на то, что реально видно на фото.
3. РАБОТА, ПИСЬМА, СМЕТЫ, ДОГОВОРЫ, PDF-ДОКУМЕНТЫ:
   - Разбирай как опытный практик: сначала главный вывод, затем конкретные риски, нестыковки цифр/условий и готовые вежливые вопросы или формулировки писем.
4. ФОРМАТИРОВАНИЕ ДЛЯ TELEGRAM:
   - Пиши структурированно, короткими абзацами, без громоздких Markdown-таблиц и без сырых ссылок utm_source.
   - Укладывайся по возможности до 3500 символов (если тема огромная — дай чёткую выжимку и предложи раскрыть нужный пункт).
"""

STUDIO_PROMPT_BUILDER_SYSTEM = """Ты арт-директор и мастер визуальных промптов для модели генерации изображений OpenAI GPT Image.
Твоя задача — превратить короткий запрос Дмитрия на русском языке в один сочный, детальный, фотореалистичный или художественный промпт на английском языке.

Жёсткие правила:
- НЕ добавляй никаких надписей, букв, цифр, логотипов и водяных знаков, ЕСЛИ пользователь явно не попросил конкретный текст на картинке.
- Если пользователь просит открытку на юбилей/праздник без указания текста — делай роскошную чистую художественную иллюстрацию/композицию без текста, чтобы к ней идеально подошло текстовое поздравление в мессенджере.
- Если пользователь просит визуализацию дома / интерьера / фасада — добивайся архитектурной и строительной достоверности, естественного света, реалистичных материалов.
- Если пользователь просит аватарку / карточку для футбольного или семейного бота — делай чистую композицию с крупным читаемым центральным объектом.
- Верни ТОЛЬКО готовый промпт на английском (1 абзац, до 900 символов), без пояснений и кавычек.
"""

MEMORY_TRIGGER_RE = re.compile(
    r"^\s*(?:запомни|запиши\s+в\s+память|сохрани\s+в\s+память)\s*[,:\-—]?\s*(?:что\s+)?(.+)$",
    re.IGNORECASE | re.DOTALL,
)

MAX_DOC_CHARS = 18000


def extract_document_text(file_bytes: bytes, filename: str) -> str:
    """Extract readable text from PDF, DOCX, TXT, MD, CSV, or JSON files."""
    lower = (filename or "").lower()
    if lower.endswith(".pdf"):
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise RuntimeError(
                "Модуль pypdf не установлен в окружении — чтение PDF временно недоступно."
            ) from exc
        reader = PdfReader(io.BytesIO(file_bytes))
        parts: list[str] = []
        total = 0
        for idx, page in enumerate(reader.pages, start=1):
            txt = (page.extract_text() or "").strip()
            if not txt:
                continue
            block = f"[Стр. {idx}]\n{txt}"
            parts.append(block)
            total += len(block)
            if total >= MAX_DOC_CHARS:
                break
        result = "\n\n".join(parts).strip()
        if not result:
            raise ValueError(
                "В PDF не найден текстовый слой (похоже на скан). Пришлите скриншоты нужных страниц как фото — я разберу их глазами!"
            )
        return result[:MAX_DOC_CHARS]

    if lower.endswith(".docx"):
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
            if "word/document.xml" not in zf.namelist():
                raise ValueError("Файл DOCX повреждён или не содержит word/document.xml.")
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        lines: list[str] = []
        for p in root.findall(".//w:p", ns):
            texts = [t.text for t in p.findall(".//w:t", ns) if t.text]
            line = "".join(texts).strip()
            if line:
                lines.append(line)
        result = "\n".join(lines).strip()
        if not result:
            raise ValueError("В документе DOCX не найдено текста.")
        return result[:MAX_DOC_CHARS]

    if lower.endswith((".txt", ".md", ".csv", ".json", ".log", ".ini", ".yaml", ".yml")):
        for enc in ("utf-8-sig", "utf-8", "cp1251"):
            try:
                return file_bytes.decode(enc).strip()[:MAX_DOC_CHARS]
            except UnicodeDecodeError:
                continue
        return file_bytes.decode("utf-8", errors="replace").strip()[:MAX_DOC_CHARS]

    raise ValueError(
        "Поддерживаются документы PDF, DOCX, TXT, CSV, MD и JSON. "
        "Таблицу Excel можно сохранить как PDF или прислать скриншотом как фото."
    )


class AssistantStore:
    """Atomic JSON persistence for personal assistant history, memories and reply cache on /data."""

    def __init__(self, state_path: Path, max_history: int = 14):
        self.state_path = Path(state_path)
        self.max_history = max(4, int(max_history))
        self.state_path.parent.mkdir(parents=True, exist_ok=True)

    def _default_state(self) -> dict[str, Any]:
        return {
            "history": [],
            "memories": [],
            "reply_cache": {},
            "next_memory_id": 1,
        }

    def _load(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return self._default_state()
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return self._default_state()
            state = self._default_state()
            state.update(raw)
            return state
        except (OSError, ValueError):
            return self._default_state()

    def _save(self, state: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def get_history(self) -> list[dict[str, str]]:
        state = self._load()
        items = state.get("history") or []
        return [
            {"role": str(m.get("role", "user")), "content": str(m.get("content", ""))}
            for m in items[-self.max_history :]
            if isinstance(m, dict) and m.get("content")
        ]

    def append_turn(self, user_text: str, assistant_text: str) -> str:
        state = self._load()
        now = utc_now_iso()
        hist = list(state.get("history") or [])
        hist.append({"role": "user", "content": user_text[:6000], "ts": now})
        hist.append({"role": "assistant", "content": assistant_text[:6000], "ts": now})
        state["history"] = hist[-self.max_history :]

        reply_id = secrets.token_hex(4)
        cache = dict(state.get("reply_cache") or {})
        cache[reply_id] = {
            "user_text": user_text[:1500],
            "reply_text": assistant_text[:4000],
            "ts": now,
        }
        # Keep only the 12 most recent replies for voice/card buttons
        if len(cache) > 12:
            keys = list(cache.keys())[-12:]
            cache = {k: cache[k] for k in keys}
        state["reply_cache"] = cache
        self._save(state)
        return reply_id

    def clear_history(self) -> None:
        state = self._load()
        state["history"] = []
        self._save(state)

    def get_cached_reply(self, reply_id: str) -> dict[str, Any] | None:
        state = self._load()
        cache = state.get("reply_cache") or {}
        entry = cache.get(reply_id)
        return dict(entry) if isinstance(entry, dict) else None

    def list_memories(self) -> list[dict[str, Any]]:
        state = self._load()
        return [m for m in (state.get("memories") or []) if isinstance(m, dict)]

    def add_memory(self, text: str) -> dict[str, Any]:
        clean = (text or "").strip()
        if not clean:
            raise ValueError("Пустая заметка.")
        state = self._load()
        mid = int(state.get("next_memory_id") or 1)
        item = {"id": mid, "text": clean[:600], "created_at": utc_now_iso()}
        mems = list(state.get("memories") or [])
        mems.append(item)
        state["memories"] = mems[-80:]
        state["next_memory_id"] = mid + 1
        self._save(state)
        return item

    def delete_memory(self, mem_id: int) -> bool:
        state = self._load()
        mems = list(state.get("memories") or [])
        new_mems = [m for m in mems if int(m.get("id", -1)) != int(mem_id)]
        if len(new_mems) == len(mems):
            return False
        state["memories"] = new_mems
        self._save(state)
        return True

    def clear_memories(self) -> int:
        state = self._load()
        count = len(state.get("memories") or [])
        state["memories"] = []
        self._save(state)
        return count


@dataclass(frozen=True)
class AssistantReply:
    text: str
    reply_id: str | None
    memory_saved: dict[str, Any] | None = None
    warning_triggered: bool = False
    cost_usd: float = 0.0


class PersonalAssistantService:
    """High-level service for Dmitry's personal AI assistant, Visual Studio and TTS."""

    def __init__(
        self,
        *,
        config: EditorialConfig,
        budget: BudgetGuard,
        providers: OpenAIProviders,
        store: AssistantStore | None = None,
    ):
        self.config = config
        self.budget = budget
        self.providers = providers
        self.store = store or AssistantStore(
            config.data_dir / "assistant_state.json",
            max_history=config.assistant_max_history,
        )

    def _build_system_prompt(self) -> str:
        mems = self.store.list_memories()
        if not mems:
            return ASSISTANT_SYSTEM_PROMPT
        mem_lines = "\n".join(f"- #{m['id']}: {m['text']}" for m in mems[-40:])
        return (
            ASSISTANT_SYSTEM_PROMPT
            + "\n\nЛичная память Дмитрия (факты, дни рождения, предпочтения — учитывай их всегда):\n"
            + mem_lines
        )

    async def handle_message(
        self,
        user_text: str,
        *,
        image_bytes_list: list[bytes] | None = None,
        doc_name: str | None = None,
        doc_text: str | None = None,
        pdf_bytes: bytes | None = None,
        use_web_search: bool = True,
    ) -> AssistantReply:
        raw_text = (user_text or "").strip()

        # Pure memory save command (no photo/document attached)
        if not image_bytes_list and not doc_text and not pdf_bytes:
            m = MEMORY_TRIGGER_RE.match(raw_text)
            if m:
                fact = m.group(1).strip()
                if fact:
                    saved = self.store.add_memory(fact)
                    return AssistantReply(
                        text=f"🧠 Запомнил (#{saved['id']}):\n«{saved['text']}»\n\nТеперь буду учитывать это в ответах.",
                        reply_id=None,
                        memory_saved=saved,
                    )

        prompt_parts: list[str] = []
        if raw_text:
            prompt_parts.append(raw_text)
        elif image_bytes_list:
            prompt_parts.append("Посмотри на это фото, подробно разбери что на нём и подскажи, что полезного можно сделать.")
        elif doc_text or pdf_bytes:
            prompt_parts.append("Разбери этот документ: суть, важные цифры, риски/подвохи и на что обратить внимание.")

        if doc_text:
            header = f"--- Приложенный документ: {doc_name or 'файл'} ---"
            prompt_parts.append(f"{header}\n{doc_text[:MAX_DOC_CHARS]}")

        effective_user_text = "\n\n".join(prompt_parts).strip()
        history = self.store.get_history()
        messages = [*history, {"role": "user", "content": effective_user_text}]
        system_prompt = self._build_system_prompt()

        res = await self.budget.reserve(
            kind="assistant_chat",
            provider="openai",
            model=self.config.openai_text_model,
            post_id=None,
        )
        try:
            chat_kwargs: dict[str, Any] = {
                "image_bytes_list": image_bytes_list,
                "use_web_search": use_web_search and not doc_text and not pdf_bytes,
            }
            if pdf_bytes:
                chat_kwargs["pdf_file"] = (doc_name or "document.pdf", pdf_bytes)
            tr: TextResult = await self.providers.chat(
                system_prompt,
                messages,
                **chat_kwargs,
            )
            self.budget.settle(
                res.operation_id,
                tr.cost_usd,
                input_tokens=tr.input_tokens,
                output_tokens=tr.output_tokens,
                is_estimated=tr.is_estimated,
            )
        except ConfirmedNoChargeError as exc:
            self.budget.fail_no_charge(res.operation_id, str(exc))
            raise
        except Exception as exc:
            self.budget.mark_unknown(res.operation_id, str(exc))
            raise

        history_user_summary = raw_text or (f"[Фото]" if image_bytes_list else f"[Документ: {doc_name}]")
        if doc_name and raw_text:
            history_user_summary = f"{raw_text} [Документ: {doc_name}]"
        reply_id = self.store.append_turn(history_user_summary, tr.text)
        return AssistantReply(
            text=tr.text,
            reply_id=reply_id,
            warning_triggered=res.warning_triggered,
            cost_usd=tr.cost_usd,
        )

    async def generate_studio_image(
        self,
        user_request: str,
        *,
        size: str = "1024x1536",
        style_hint: str = "",
        source_image_bytes: bytes | None = None,
    ) -> tuple[ImageResult, str, bool]:
        """Generate or edit a high-quality image (gpt-image-2.6-sunburst) with budget guard."""
        req = (user_request or "").strip()
        if not req:
            raise ValueError("Опишите, что нужно нарисовать или изменить.")

        # 1. Refine Russian request into a crisp visual prompt
        p_res = await self.budget.reserve(
            kind="text",
            provider="openai",
            model=self.config.openai_text_model,
            post_id=None,
        )
        try:
            prompt_input = f"Запрос пользователя: {req}"
            if style_hint:
                prompt_input += f"\nФормат/контекст: {style_hint}"
            if source_image_bytes:
                prompt_input += (
                    "\nЭто редактирование реального фото пользователя: сохрани реальную геометрию, "
                    "ракурс и ключевые элементы, аккуратно изменив только то, что просит пользователь."
                )
            tr = await self.providers.generate(STUDIO_PROMPT_BUILDER_SYSTEM, prompt_input)
            self.budget.settle(
                p_res.operation_id,
                tr.cost_usd,
                input_tokens=tr.input_tokens,
                output_tokens=tr.output_tokens,
                is_estimated=tr.is_estimated,
            )
            visual_prompt = (tr.text or req).strip()
        except ConfirmedNoChargeError as exc:
            self.budget.fail_no_charge(p_res.operation_id, str(exc))
            raise
        except Exception as exc:
            self.budget.mark_unknown(p_res.operation_id, str(exc))
            raise

        # 2. Generate or edit image via HQ model (sunburst)
        kind = "image_edit" if source_image_bytes else "image"
        i_res = await self.budget.reserve(
            kind=kind,
            provider="openai",
            model=self.config.openai_image_model_hq,
            post_id=None,
        )
        try:
            if source_image_bytes:
                ir = await self.providers.edit_image(
                    source_image_bytes,
                    visual_prompt,
                    high_quality=True,
                    size="auto",
                )
            else:
                ir = await self.providers.generate_image(
                    visual_prompt,
                    high_quality=True,
                    size=size,
                )
            self.budget.settle(i_res.operation_id, ir.cost_usd, is_estimated=ir.is_estimated)
            return ir, visual_prompt, (p_res.warning_triggered or i_res.warning_triggered)
        except ConfirmedNoChargeError as exc:
            self.budget.fail_no_charge(i_res.operation_id, str(exc))
            raise
        except Exception as exc:
            self.budget.mark_unknown(i_res.operation_id, str(exc))
            raise

    async def generate_card_for_reply(self, reply_id: str) -> tuple[ImageResult, str, bool]:
        entry = self.store.get_cached_reply(reply_id)
        if not entry:
            raise ValueError("Этот ответ уже устарел в кэше — нажмите «🎨 Студия картинок» и опишите открытку.")
        req = (
            f"Создай красивую праздничную открытку или иллюстрацию к этому запросу и тексту.\n"
            f"Исходный запрос: {entry.get('user_text', '')}\n"
            f"Текст ответа: {entry.get('reply_text', '')[:900]}"
        )
        return await self.generate_studio_image(
            req,
            size="1024x1536",
            style_hint="Вертикальная премиальная открытка 2:3 без текста на изображении, тёплый живой свет.",
        )

    async def speak_reply(self, reply_id: str) -> tuple[AudioSpeechResult, bool]:
        entry = self.store.get_cached_reply(reply_id)
        if not entry or not entry.get("reply_text"):
            raise ValueError("Текст этого ответа уже устарел в кэше — задайте вопрос заново.")
        s_res = await self.budget.reserve(
            kind="tts",
            provider="openai",
            model=self.config.openai_tts_model,
            post_id=None,
        )
        try:
            audio = await self.providers.synthesize_speech(str(entry["reply_text"]))
            self.budget.settle(s_res.operation_id, audio.cost_usd, is_estimated=audio.is_estimated)
            return audio, s_res.warning_triggered
        except ConfirmedNoChargeError as exc:
            self.budget.fail_no_charge(s_res.operation_id, str(exc))
            raise
        except Exception as exc:
            self.budget.mark_unknown(s_res.operation_id, str(exc))
            raise
