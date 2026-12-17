"""Tests for Dmitry's Personal AI Assistant, Visual Studio, TTS, document extraction & mode switching."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock
import zipfile

from aiogram import Dispatcher, types

from editorial.assistant import (
    AssistantStore,
    PersonalAssistantService,
    extract_document_text,
)
from editorial.bot import build_editorial_router
from editorial.budget import BudgetExceededError, BudgetGuard
from editorial.config import EditorialConfig
from editorial.db import EditorialDB
from editorial.memory import EditorialMemory
from editorial.providers import AudioSpeechResult, ImageResult, SpeechResult, TextResult
from editorial.publisher import ChannelPublisher
from editorial.workflow import EditorialService


class FakeAssistantProviders:
    def __init__(self) -> None:
        self.chat_calls: list[dict] = []
        self.gen_calls: list[tuple[str, str]] = []
        self.img_calls: list[dict] = []
        self.edit_calls: list[dict] = []
        self.tts_calls: list[str] = []

    async def chat(
        self,
        system_prompt,
        messages,
        *,
        image_bytes_list=None,
        pdf_file=None,
        use_web_search=True,
    ):
        self.chat_calls.append(
            {
                "system": system_prompt,
                "messages": messages,
                "has_images": bool(image_bytes_list),
                "pdf_file": pdf_file,
                "web": use_web_search,
            }
        )
        return TextResult(
            text="Вариант 1: С юбилеем, тётя Лена!\nВариант 2: Теплого праздника!\nВариант 3: Пусть сад цветёт!",
            model="gpt-6.3-astra",
            input_tokens=400,
            output_tokens=150,
            cost_usd=0.02,
        )

    async def generate(self, system_prompt, user_prompt, image_bytes_list=None):
        self.gen_calls.append((system_prompt, user_prompt))
        return TextResult(
            text="Warm festive peony bouquet in golden morning sunlight, fine art card, no text",
            model="gpt-6.3-astra",
            input_tokens=120,
            output_tokens=40,
            cost_usd=0.005,
        )

    async def generate_image(self, prompt, high_quality=False, *, size="1536x1024"):
        self.img_calls.append({"prompt": prompt, "hq": high_quality, "size": size})
        return ImageResult(
            image_bytes=b"\xff\xd8\xff\xe0FAKE_JPEG_IMG",
            model="gpt-image-2.6-sunburst",
            cost_usd=0.22,
        )

    async def edit_image(self, image_bytes, prompt, *, high_quality=True, size="auto"):
        self.edit_calls.append({"bytes_len": len(image_bytes), "prompt": prompt, "hq": high_quality, "size": size})
        return ImageResult(
            image_bytes=b"\xff\xd8\xff\xe0FAKE_EDITED_JPEG",
            model="gpt-image-2.6-sunburst",
            cost_usd=0.24,
        )

    async def synthesize_speech(self, text, *, voice=None, instructions=None):
        self.tts_calls.append(text)
        return AudioSpeechResult(
            audio_bytes=b"OggS_FAKE_OPUS_VOICE",
            model="gpt-4o-mini-tts",
            voice="coral",
            cost_usd=0.01,
        )

    async def transcribe(self, audio_bytes, filename="voice.ogg"):
        return SpeechResult(text="Придумай тёте Лене поздравление на 65 лет", model="gpt-transcribe", cost_usd=0.01)

    async def research(self, system_prompt, query_prompt):
        return await self.generate(system_prompt, query_prompt)

    async def inspect_image(self, image_bytes, post_text, image_prompt):
        raise NotImplementedError


def _make_sample_docx(text_lines: list[str]) -> bytes:
    buf = io.BytesIO()
    body = "".join(
        f"<w:p><w:r><w:t>{line}</w:t></w:r></w:p>" for line in text_lines
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml)
    return buf.getvalue()


class PersonalAssistantTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="assistant-test-")
        self.tmp_dir = Path(self._tmp.name)
        self.config = EditorialConfig(
            bot_token="123456:FAKE",
            owner_tg_id=777,
            channel_id="@main_ch",
            test_channel_id="@test_ch",
            openai_api_key="sk-test",
            allow_main_channel_publish=False,
            default_bot_mode="assistant",
            data_dir=self.tmp_dir,
            monthly_budget_usd=25.0,
            budget_warn_usd=20.0,
        )
        self.db = EditorialDB(self.config.db_path)
        self.budget = BudgetGuard(self.db, self.config)
        self.providers = FakeAssistantProviders()
        self.assistant = PersonalAssistantService(
            config=self.config, budget=self.budget, providers=self.providers
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_memory_command_persists_without_api_and_injects_into_chat(self) -> None:
        res = await self.assistant.handle_message("Запомни: у тёти Лены ДР 14 марта, любит пионы и дачу")
        self.assertIsNotNone(res.memory_saved)
        self.assertEqual(len(self.providers.chat_calls), 0)
        self.assertEqual(self.budget.get_summary()["monthly_spend_usd"], 0.0)

        # Reload store from disk to verify persistence across restarts
        store2 = AssistantStore(self.config.data_dir / "assistant_state.json")
        self.assertEqual(len(store2.list_memories()), 1)
        self.assertIn("тёти Лены", store2.list_memories()[0]["text"])

        # Next chat turn must include saved memory in system prompt
        reply = await self.assistant.handle_message("Придумай поздравление тёте Лене на 65 лет")
        self.assertIsNotNone(reply.reply_id)
        self.assertEqual(len(self.providers.chat_calls), 1)
        self.assertIn("тёти Лены ДР 14 марта", self.providers.chat_calls[0]["system"])
        self.assertGreater(self.budget.get_summary()["monthly_spend_usd"], 0.0)

        # Clear dialog history preserves long-term memories
        self.assistant.store.clear_history()
        self.assertEqual(self.assistant.store.get_history(), [])
        self.assertEqual(len(self.assistant.store.list_memories()), 1)

    async def test_card_for_reply_studio_edit_and_tts(self) -> None:
        reply = await self.assistant.handle_message("Поздравление для Насти")
        assert reply.reply_id is not None

        # 1. Card for reply (vertical 2:3)
        img, _p, _w = await self.assistant.generate_card_for_reply(reply.reply_id)
        self.assertEqual(img.image_bytes, b"\xff\xd8\xff\xe0FAKE_JPEG_IMG")
        self.assertEqual(self.providers.img_calls[-1]["size"], "1024x1536")
        self.assertTrue(self.providers.img_calls[-1]["hq"])

        # 2. Home photo edit via /images/edits
        edited, _p2, _w2 = await self.assistant.generate_studio_image(
            "Добавь дровяной камин и тёплое дерево",
            source_image_bytes=b"\xff\xd8\xff\xe0ROOM_PHOTO",
        )
        self.assertEqual(edited.image_bytes, b"\xff\xd8\xff\xe0FAKE_EDITED_JPEG")
        self.assertEqual(len(self.providers.edit_calls), 1)

        # 3. TTS voice synthesis
        audio, _w3 = await self.assistant.speak_reply(reply.reply_id)
        self.assertEqual(audio.audio_bytes, b"OggS_FAKE_OPUS_VOICE")
        self.assertEqual(len(self.providers.tts_calls), 1)

    def test_extract_document_text_docx_and_txt(self) -> None:
        docx_bytes = _make_sample_docx(["Смета на отопление дома", "Итого 427 057 руб."])
        txt = extract_document_text(docx_bytes, "smeta.docx")
        self.assertIn("Смета на отопление дома", txt)
        self.assertIn("427 057", txt)

        csv_txt = extract_document_text("Позиция;Цена\nРадиатор;24120".encode("cp1251"), "price.csv")
        self.assertIn("Радиатор;24120", csv_txt)

        with self.assertRaises(ValueError):
            extract_document_text(b"binary", "archive.zip")

    async def test_budget_limit_blocks_assistant_calls(self) -> None:
        tight_cfg = EditorialConfig(
            bot_token="123456:FAKE",
            owner_tg_id=777,
            channel_id="@main_ch",
            test_channel_id="@test_ch",
            openai_api_key="sk-test",
            data_dir=self.tmp_dir,
            monthly_budget_usd=0.01,
            budget_warn_usd=0.005,
        )
        tight_budget = BudgetGuard(self.db, tight_cfg)
        tight_as = PersonalAssistantService(
            config=tight_cfg, budget=tight_budget, providers=self.providers
        )
        with self.assertRaises(BudgetExceededError):
            await tight_as.handle_message("Подскажи завтрак от папы")

    async def test_bot_mode_switch_and_non_owner_blocked(self) -> None:
        memory = EditorialMemory(self.db, self.config.profile_path)
        service = EditorialService(
            config=self.config,
            db=self.db,
            memory=memory,
            budget=self.budget,
            text_provider=self.providers,
            image_provider=self.providers,
            vision_provider=self.providers,
            speech_provider=self.providers,
            search_provider=self.providers,
        )
        fake_bot = MagicMock()
        fake_bot.send_message = AsyncMock()
        fake_bot.send_photo = AsyncMock()
        fake_bot.send_voice = AsyncMock()
        publisher = ChannelPublisher(self.config, self.db, MagicMock())
        router = build_editorial_router(
            config=self.config,
            db=self.db,
            memory=memory,
            budget=self.budget,
            service=service,
            publisher=publisher,
            providers=self.providers,
            bot=fake_bot,
            assistant=self.assistant,
        )
        dp = Dispatcher()
        dp.include_router(router)

        # Non-owner callback rejected
        stranger_cb = MagicMock(spec=types.CallbackQuery)
        stranger_cb.from_user = MagicMock(id=9999)
        stranger_cb.message = MagicMock(chat=MagicMock(id=9999, type="private"))
        stranger_cb.data = "as:studio"
        stranger_cb.answer = AsyncMock()
        await dp.propagate_event("callback_query", stranger_cb)
        stranger_cb.answer.assert_awaited()
        self.assertEqual(fake_bot.send_message.await_count, 0)

        # Owner switches assistant -> editorial -> persists in SQLite settings
        owner_cb = MagicMock(spec=types.CallbackQuery)
        owner_cb.from_user = MagicMock(id=777)
        owner_cb.message = MagicMock(chat=MagicMock(id=777, type="private"))
        owner_cb.data = "as:mode:editorial"
        owner_cb.answer = AsyncMock()
        await dp.propagate_event("callback_query", owner_cb)
        self.assertEqual(self.db.get_setting("bot_mode"), "editorial")

    async def test_native_pdf_passed_without_pypdf_dependency(self) -> None:
        pdf_sample = b"%PDF-1.4\n%fake-pdf-content\n"
        rep = await self.assistant.handle_message(
            "Проверь смету в PDF",
            doc_name="smeta.pdf",
            pdf_bytes=pdf_sample,
        )
        self.assertTrue(rep.reply_id)
        self.assertEqual(len(self.providers.chat_calls), 1)
        call = self.providers.chat_calls[0]
        self.assertEqual(call["pdf_file"], ("smeta.pdf", pdf_sample))
        self.assertFalse(call["web"])


if __name__ == "__main__":
    unittest.main()
