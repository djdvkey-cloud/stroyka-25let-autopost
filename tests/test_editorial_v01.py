"""Comprehensive mocked test suite covering all 12 Round 3 acceptance scenarios for v0.1."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest

from editorial.budget import BudgetExceededError, BudgetGuard
from editorial.config import EditorialConfig
from editorial.db import EditorialDB, SCHEMA_VERSION
from editorial.memory import EditorialMemory
from editorial.models import (
    DeliveryMode,
    EditorialMode,
    MediaRecord,
    MemoryScope,
    PostStatus,
    UsageStatus,
    classify_delivery_mode,
)
from editorial.providers import (
    ConfirmedNoChargeError,
    ImageResult,
    SpeechResult,
    TextResult,
    VisionResult,
)
from editorial.publisher import ChannelPublisher
from editorial.workflow import (
    ContentTooLongError,
    EditorialService,
    PermissionDeniedError,
)


class FakeProviders:
    """Deterministic mock implementing all 5 provider protocols with zero network calls."""

    def __init__(self) -> None:
        self.text_calls: list[tuple[str, str]] = []
        self.search_calls: list[tuple[str, str]] = []
        self.image_calls: list[tuple[str, bool]] = []
        self.vision_calls: int = 0
        self.speech_calls: int = 0
        self.next_text: str = (
            "Два месяца назад я закончил заметку мыслью о связке опыта стройки, Revit и ИИ.\n\n"
            "За это время проверил эту связку на реальных рабочих задачах.\n\n"
            "🔩 #25летСтройки #Revit #ИИ"
        )
        self.next_verdict_proposal: str = (
            "ТЕМА: Связка опыта стройки, Revit и ИИ\n"
            "ВОПРОС: Где ИИ в проектировании КР реально экономит время, а где его нельзя пускать без контроля?"
        )
        self.next_speech: str = "Сделай текст чуть короче и проще, убери лишние термины."
        self.vision_sequence: list[VisionResult] = [
            VisionResult(
                approved=False,
                issues=["Рабочий без каски", "Арматура висит в воздухе"],
                improved_prompt="Photorealistic Russian construction site, workers wearing hardhats, grounded rebar cage",
                model="gpt-6.1-terra",
                input_tokens=500,
                output_tokens=120,
                cost_usd=0.02,
            ),
            VisionResult(
                approved=True,
                issues=[],
                improved_prompt=None,
                model="gpt-6.1-terra",
                input_tokens=500,
                output_tokens=80,
                cost_usd=0.02,
            ),
        ]

    async def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        image_bytes_list: list[bytes] | None = None,
    ) -> TextResult:
        self.text_calls.append((system_prompt, user_prompt))
        self.last_image_bytes_list = image_bytes_list
        return TextResult(
            text=self.next_text,
            model="gpt-6.1-terra",
            input_tokens=800,
            output_tokens=350,
            cost_usd=0.03,
        )

    async def research(self, system_prompt: str, query_prompt: str) -> TextResult:
        self.search_calls.append((system_prompt, query_prompt))
        if "ТЕМА:" in system_prompt and "ВОПРОС:" in system_prompt:
            txt = self.next_verdict_proposal
        else:
            txt = self.next_text
        return TextResult(
            text=txt,
            model="gpt-6.1-terra",
            input_tokens=900,
            output_tokens=400,
            cost_usd=0.04,
            sources=["СП 63.13330 — https://example.org/sp63"],
        )

    async def generate_image(self, prompt: str, high_quality: bool = False) -> ImageResult:
        self.image_calls.append((prompt, high_quality))
        model = "gpt-image-2.6-sunburst" if high_quality else "gpt-image-2.6-flare"
        return ImageResult(
            image_bytes=b"\xff\xd8\xff\xe0FAKE_JPEG_DATA_" + str(len(self.image_calls)).encode(),
            model=model,
            revised_prompt=prompt,
            cost_usd=0.20 if high_quality else 0.06,
        )

    async def inspect_image(
        self, image_bytes: bytes, post_text: str, image_prompt: str
    ) -> VisionResult:
        idx = min(self.vision_calls, len(self.vision_sequence) - 1)
        self.vision_calls += 1
        return self.vision_sequence[idx]

    async def transcribe(self, audio_bytes: bytes, filename: str = "voice.ogg") -> SpeechResult:
        self.speech_calls += 1
        return SpeechResult(text=self.next_speech, model="gpt-transcribe", cost_usd=0.01)


class FakeTelegramSender:
    """In-memory mock for Telegram channel sending with fault injection."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str | None]] = []
        self._next_msg_id = 100
        self.fail_on_text: Exception | None = None
        self.fail_on_photo: Exception | None = None

    def _alloc_id(self) -> int:
        self._next_msg_id += 1
        return self._next_msg_id

    async def send_text(self, chat_id: str, text: str) -> int:
        if self.fail_on_text is not None:
            raise self.fail_on_text
        mid = self._alloc_id()
        self.sent.append(("text", chat_id, text))
        return mid

    async def send_photo(
        self, chat_id: str, media: MediaRecord, caption: str | None = None
    ) -> int:
        if self.fail_on_photo is not None:
            raise self.fail_on_photo
        mid = self._alloc_id()
        self.sent.append(("photo", chat_id, caption))
        return mid

    async def send_video(
        self, chat_id: str, media: MediaRecord, caption: str | None = None
    ) -> int:
        mid = self._alloc_id()
        self.sent.append(("video", chat_id, caption))
        return mid

    async def send_media_group(
        self, chat_id: str, media_items: list[MediaRecord], caption: str | None = None
    ) -> list[int]:
        if self.fail_on_photo is not None:
            raise self.fail_on_photo
        ids = [self._alloc_id() for _ in media_items]
        self.sent.append(("media_group", chat_id, caption))
        return ids


class EditorialV01TestSuite(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.owner_id = 777001
        self.stranger_id = 999888
        self.config = EditorialConfig(
            bot_token="TEST:TOKEN",
            owner_tg_id=self.owner_id,
            channel_id="@stroyka_25let",
            test_channel_id="-100999000111",
            openai_api_key="sk-test-dummy",
            allow_main_channel_publish=True,
            data_dir=self.root / "data",
            monthly_budget_usd=15.0,
            budget_warn_usd=12.0,
            post_budget_limit_usd=1.5,
            max_auto_image_attempts=2,
            late_publish_window_minutes=15,
        )
        self.config.ensure_dirs()
        self.db = EditorialDB(self.config.db_path)
        self.memory = EditorialMemory(self.db, self.config.profile_path)
        self.budget = BudgetGuard(self.db, self.config)
        self.providers = FakeProviders()
        self.sender = FakeTelegramSender()
        self.service = EditorialService(
            config=self.config,
            db=self.db,
            memory=self.memory,
            budget=self.budget,
            text_provider=self.providers,
            image_provider=self.providers,
            vision_provider=self.providers,
            speech_provider=self.providers,
            search_provider=self.providers,
        )
        self.publisher = ChannelPublisher(self.config, self.db, self.sender)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ---- Database invariants, backup & archive import ----

    def test_db_schema_7_tables_delete_mode_and_backup(self) -> None:
        self.assertEqual(self.db.get_schema_version(), SCHEMA_VERSION)
        self.assertEqual(self.db.get_journal_mode(), "DELETE")
        self.assertEqual(
            self.db.list_tables(),
            [
                "api_usage",
                "media",
                "memory_items",
                "post_versions",
                "posts",
                "published_archive",
                "settings",
            ],
        )
        backup_file = self.db.backup_to(self.config.backups_dir / "editorial_bak.db")
        self.assertTrue(backup_file.is_file())
        restored = EditorialDB(backup_file)
        self.assertEqual(restored.get_schema_version(), SCHEMA_VERSION)

        # Archive import skips service messages and imports real posts idempotently
        snap = self.root / "posts_snapshot.json"
        snap.write_text(
            json.dumps(
                [
                    {"id": 1, "date": "2026-08-25", "views": "", "text": "Channel created"},
                    {
                        "id": 25,
                        "date": "2026-10-09T19:25:03+00:00",
                        "views": "7",
                        "text": "Последние полтора года я много работаю в Revit. " + ("текст " * 25) + "#Revit",
                    },
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.assertEqual(self.memory.import_archive_snapshot(snap), 1)
        self.assertEqual(self.memory.import_archive_snapshot(snap), 1)
        self.assertEqual(len(self.db.list_archive()), 1)

    # ---- Scenario 1: Generation in all 3 modes ----

    async def test_01_generate_first_post_all_three_modes(self) -> None:
        # Mode A: Autonomous
        post_a, ver_a, _w = await self.service.create_autonomous_post(
            self.owner_id, topic_hint="Связка опыта стройки, Revit и ИИ"
        )
        self.assertEqual(post_a.mode, EditorialMode.AUTONOMOUS)
        self.assertEqual(post_a.status, PostStatus.AWAITING_APPROVAL)
        self.assertEqual(ver_a.version_no, 1)
        self.assertIn("ЗАПРЕЩЕНО придумывать личный опыт", self.providers.search_calls[0][0])

        # Mode B: Verdict (with comment + neutral fallback without comment)
        post_b, q, _w = await self.service.propose_verdict_topic(self.owner_id)
        self.assertEqual(post_b.status, PostStatus.IDEA)
        self.assertTrue(len(q) > 10)
        post_b2, ver_b2, _w = await self.service.complete_verdict_post(
            self.owner_id, post_b.id, author_comment="ИИ снимает рутину, но арматуру проверяю сам."
        )
        self.assertEqual(post_b2.status, PostStatus.AWAITING_APPROVAL)
        self.assertEqual(ver_b2.version_no, 1)

        post_b_fb, _q2, _w = await self.service.propose_verdict_topic(self.owner_id)
        post_b_fb2, _v, _w = await self.service.complete_verdict_post(
            self.owner_id, post_b_fb.id, author_comment=None
        )
        self.assertEqual(post_b_fb2.status, PostStatus.AWAITING_APPROVAL)

        # Mode C: Author initiative
        post_c, ver_c, _w = await self.service.create_initiative_post(
            self.owner_id, raw_input="Сегодня проверили смету отопления дома по модели Revit."
        )
        self.assertEqual(post_c.mode, EditorialMode.INITIATIVE)
        self.assertEqual(ver_c.version_no, 1)

    # ---- Scenario 2: Image generation with 2-attempt vision review & external prompts ----

    async def test_02_image_generation_vision_retry_and_external_prompts(self) -> None:
        post, ver1, _w = await self.service.create_autonomous_post(self.owner_id, "Зимний монолит")
        upd, ver2, media, issues, _w = await self.service.generate_illustration(
            self.owner_id, post.id, high_quality=False
        )
        # First vision failed -> retried once with improved_prompt -> second approved (total 2 attempts)
        self.assertEqual(len(self.providers.image_calls), 2)
        self.assertEqual(self.providers.vision_calls, 2)
        self.assertEqual(media.model_used, "gpt-image-2.6-flare")
        self.assertEqual(media.vision_verdict, "OK")
        self.assertEqual(issues, [])
        self.assertEqual(ver2.version_no, ver1.version_no + 1)
        self.assertEqual(ver2.media_ids, [media.id])
        self.assertTrue(Path(media.file_path).is_file())

        # Nano Banana & Google Flow prompts
        nb_prompt, _w = await self.service.prepare_external_visual_brief(
            self.owner_id, upd.id, "nano_banana"
        )
        flow_prompt, _w = await self.service.prepare_external_visual_brief(
            self.owner_id, upd.id, "google_flow"
        )
        self.assertTrue(len(nb_prompt) > 10)
        self.assertTrue(len(flow_prompt) > 10)

    # ---- Scenario 3: Long text (>1024) with photo & >4096 rejection ----

    async def test_03_long_text_with_photo_and_4096_guard(self) -> None:
        self.providers.next_text = "Абзац из реального опыта. " * 65  # ~1690 chars (>1024, <=4096)
        post, _v1, _w = await self.service.create_autonomous_post(self.owner_id, "Длинный пост")
        self.providers.vision_sequence = [
            VisionResult(approved=True, issues=[], improved_prompt=None, model="gpt-6.1-terra", cost_usd=0.01)
        ]
        upd, ver2, _m, _iss, _w = await self.service.generate_illustration(self.owner_id, post.id)
        self.assertGreater(len(ver2.text), 1024)

        self.service.approve_post(
            self.owner_id, upd.id, ver2.id, scheduled_at=None, target_channel=self.config.channel_id
        )
        outcome = await self.publisher.publish_approved_post(upd.id, expected_version_id=ver2.id)
        self.assertTrue(outcome.published)
        self.assertEqual(outcome.delivery_mode, DeliveryMode.MEDIA_THEN_TEXT)
        self.assertEqual([s[0] for s in self.sender.sent], ["photo", "text"])
        self.assertIsNone(self.sender.sent[0][2])  # photo sent without truncated caption
        self.assertEqual(self.sender.sent[1][2], ver2.text)  # full text sent separately
        self.assertEqual(len(outcome.post.published_media_ids), 1)
        self.assertIsNotNone(outcome.post.published_text_message_id)

        # >4096 characters must block approval
        self.providers.next_text = "Д" * 4105
        p_long, v_long, _w = await self.service.create_autonomous_post(self.owner_id, "Сверхдлинный")
        with self.assertRaises(ContentTooLongError):
            self.service.approve_post(self.owner_id, p_long.id, v_long.id)

    # ---- Scenario 4 & 5: Voice revision, memory scope & approval invalidation ----

    async def test_04_05_voice_revision_memory_scope_and_approval_invalidation(self) -> None:
        post, v1, _w = await self.service.create_autonomous_post(self.owner_id, "Отопление дома")
        slot = self.service.next_publish_slot()
        approved_p, approved_v1 = self.service.approve_post(
            self.owner_id, post.id, v1.id, scheduled_at=slot
        )
        self.assertEqual(approved_p.status, PostStatus.SCHEDULED)
        self.assertIsNotNone(approved_v1.approved_at)

        # Voice edit -> post-only feedback (does NOT become global preference)
        self.providers.next_speech = "Исправь этот пост: сократи вступление на один абзац."
        transcript = await self.service.transcribe_voice(self.owner_id, b"FAKE_OGG", post_id=post.id)
        self.providers.next_text = "Обновлённый текст без длинного вступления.\n\n#МойДом"
        upd, v2, scope, _w = await self.service.revise_post_text(self.owner_id, post.id, transcript)
        self.assertEqual(scope, MemoryScope.POST_ONLY)
        self.assertEqual(v2.version_no, 2)
        self.assertIsNone(v2.approved_at)
        self.assertEqual(upd.status, PostStatus.AWAITING_APPROVAL)
        self.assertIsNone(upd.scheduled_at)

        # Stale button from v1 must fail!
        with self.assertRaises(ValueError) as cm:
            self.service.approve_post(self.owner_id, post.id, v1.id, scheduled_at=slot)
        self.assertIn("STALE_VERSION", str(cm.exception))

        # Permanent rule instruction -> saved as GLOBAL preference
        upd2, v3, scope2, _w = await self.service.revise_post_text(
            self.owner_id, post.id, "Запомни на будущее: всегда начинай с конкретной ситуации."
        )
        self.assertEqual(scope2, MemoryScope.GLOBAL)
        self.assertEqual(v3.version_no, 3)
        global_prefs = self.db.get_memory_items(scope="global", category="preference")
        self.assertEqual(len(global_prefs), 1)
        self.assertIn("всегда начинай", global_prefs[0]["content"])

    # ---- Scenario 6: Repeated button clicks never duplicate publication ----

    async def test_06_duplicate_click_protection(self) -> None:
        post, v1, _w = await self.service.create_autonomous_post(self.owner_id, "Антидубль")
        self.service.approve_post(
            self.owner_id, post.id, v1.id, target_channel=self.config.channel_id
        )
        out1 = await self.publisher.publish_approved_post(post.id, expected_version_id=v1.id)
        out2 = await self.publisher.publish_approved_post(post.id, expected_version_id=v1.id)
        self.assertTrue(out1.published)
        self.assertFalse(out2.published)
        self.assertTrue(out2.duplicate_skipped)
        self.assertEqual(len(self.sender.sent), 1)

    # ---- Scenario 7: Unauthorized user blocked on every author action ----

    async def test_07_non_owner_cannot_approve_or_generate(self) -> None:
        post, v1, _w = await self.service.create_autonomous_post(self.owner_id, "Права доступа")
        with self.assertRaises(PermissionDeniedError):
            self.service.approve_post(self.stranger_id, post.id, v1.id)
        with self.assertRaises(PermissionDeniedError):
            await self.service.create_autonomous_post(self.stranger_id, "Взлом")
        with self.assertRaises(PermissionDeniedError):
            self.service.reject_post(self.stranger_id, post.id)
        # Unapproved post cannot be published directly
        with self.assertRaises(PermissionError):
            await self.publisher.publish_approved_post(post.id, expected_version_id=v1.id)

    # ---- Scenario 8: Restart recovery & 15-min late publish policy ----

    async def test_08_restart_recovery_and_overdue_policy(self) -> None:
        # Simulate crash during PUBLISHING, active op on a draft post, and reserved paid usage
        p_crash = self.db.create_post("Краш при отправке", "autonomous", status=PostStatus.PUBLISHING)
        p_op = self.db.create_post("Краш при генерации фото", "autonomous", status=PostStatus.DRAFT)
        self.db.start_operation(p_op.id, "op-crashed", "generate_image")
        self.db.reserve_usage("usage-crashed", p_op.id, "image", "openai", "gpt-image-2.6-flare", 0.08)

        # Simulate persistent queue surviving restart (one on-time <=15m, one overdue >15m)
        p_ontime, v_on, _w = await self.service.create_autonomous_post(self.owner_id, "Вовремя")
        p_late, v_late, _w = await self.service.create_autonomous_post(self.owner_id, "Просрочен")
        tz = self.config.tz
        now = datetime(2026, 12, 18, 19, 10, tzinfo=tz)
        self.service.approve_post(
            self.owner_id,
            p_ontime.id,
            v_on.id,
            scheduled_at=(now - timedelta(minutes=10)).isoformat(),
            target_channel=self.config.channel_id,
        )
        self.service.approve_post(
            self.owner_id,
            p_late.id,
            v_late.id,
            scheduled_at=(now - timedelta(hours=3)).isoformat(),
            target_channel=self.config.channel_id,
        )

        # Re-open DB as fresh process after restart
        db2 = EditorialDB(self.config.db_path)
        rec = db2.recover_interrupted_state()
        self.assertIn(p_crash.id, rec["publishing_to_unknown"])
        self.assertIn(p_op.id, rec["aborted_ops_posts"])
        self.assertEqual(len(rec["aborted_usage_ids"]), 1)

        reloaded_crash = db2.get_post(p_crash.id)
        reloaded_op = db2.get_post(p_op.id)
        assert reloaded_crash is not None and reloaded_op is not None
        self.assertEqual(reloaded_crash.status, PostStatus.DELIVERY_UNKNOWN)
        self.assertIsNone(reloaded_op.active_op_id)

        pub2 = ChannelPublisher(self.config, db2, self.sender)
        sched_report = await pub2.process_due_schedules(now=now)
        self.assertEqual(sched_report["published"], [p_ontime.id])
        self.assertEqual(sched_report["overdue_held"], [p_late.id])
        self.assertEqual(db2.get_post(p_late.id).status, PostStatus.AWAITING_APPROVAL)  # type: ignore[union-attr]

    # ---- Scenario 9 & 10: Failure after photo sent & failure on text -> DELIVERY_UNKNOWN ----

    async def test_09_10_partial_send_failure_and_text_failure_block_auto_retry(self) -> None:
        # Scenario 9: Long post (>1024), photo succeeds, text fails -> media ID persisted, DELIVERY_UNKNOWN
        self.providers.next_text = "Большой инженерный разбор. " * 60
        p1, _v1, _w = await self.service.create_autonomous_post(self.owner_id, "Частичный сбой")
        self.providers.vision_sequence = [
            VisionResult(approved=True, issues=[], improved_prompt=None, model="gpt-6.1-terra", cost_usd=0.01)
        ]
        p1, v2, _m, _iss, _w = await self.service.generate_illustration(self.owner_id, p1.id)
        self.service.approve_post(self.owner_id, p1.id, v2.id, target_channel=self.config.channel_id)

        self.sender.fail_on_text = TimeoutError("Telegram timeout on sendMessage")
        out = await self.publisher.publish_approved_post(p1.id, expected_version_id=v2.id)
        self.assertFalse(out.published)
        self.assertEqual(out.post.status, PostStatus.DELIVERY_UNKNOWN)
        self.assertEqual(len(out.post.published_media_ids), 1)
        self.assertIsNone(out.post.published_text_message_id)
        self.assertIn("MEDIA_SENT", out.error or "")

        # Automatic retry is strictly blocked in DELIVERY_UNKNOWN
        self.sender.fail_on_text = None
        retry_out = await self.publisher.publish_approved_post(p1.id, expected_version_id=v2.id)
        self.assertFalse(retry_out.published)
        self.assertTrue(retry_out.duplicate_skipped)
        self.assertEqual(len(self.sender.sent), 1)  # photo was NOT re-sent

        # Scenario 10: Text-only post fails on sendMessage -> DELIVERY_UNKNOWN
        self.providers.next_text = "Короткий текстовый пост для проверки сбоя."
        p2, v_p2, _w = await self.service.create_autonomous_post(self.owner_id, "Сбой текста")
        self.service.approve_post(self.owner_id, p2.id, v_p2.id, target_channel=self.config.channel_id)
        self.sender.fail_on_text = ConnectionError("Reset by peer")
        out2 = await self.publisher.publish_approved_post(p2.id, expected_version_id=v_p2.id)
        self.assertEqual(out2.post.status, PostStatus.DELIVERY_UNKNOWN)

    # ---- Scenario 11: Budget cap blocks paid API but keeps approved publish & user media working ----

    async def test_11_budget_limit_blocks_paid_but_preserves_publish_and_user_media(self) -> None:
        # Prepare and approve one post BEFORE hitting monthly cap
        p_ready, v_ready, _w = await self.service.create_autonomous_post(self.owner_id, "Готовый пост")
        self.service.approve_post(
            self.owner_id, p_ready.id, v_ready.id, target_channel=self.config.channel_id
        )

        # Spend up to $14.98 -> warning triggered, next paid generation ($0.06+) blocked
        self.db.reserve_usage("prev-spend", None, "text", "openai", "gpt-6.1-terra", 14.98)
        self.db.settle_usage("prev-spend", actual_usd=14.98)

        with self.assertRaises(BudgetExceededError):
            await self.service.create_autonomous_post(self.owner_id, "Сверх бюджета")

        # Already approved post STILL publishes cleanly!
        out = await self.publisher.publish_approved_post(p_ready.id, expected_version_id=v_ready.id)
        self.assertTrue(out.published)

        # Uploading own media & exporting archive/memory STILL work at budget cap!
        p_user = self.db.create_post("Свои фото", "initiative", status=PostStatus.DRAFT)
        self.db.create_version(p_user.id, "Пост со своим фото", [], "initiative")
        fake_photo = self.config.media_dir / "own.jpg"
        fake_photo.write_bytes(b"\xff\xd8\xffOWN")
        upd_u, v_u, _m = self.service.attach_user_media(
            self.owner_id, p_user.id, str(fake_photo), "photo", telegram_file_id="TG_FILE_1"
        )
        self.assertEqual(upd_u.status, PostStatus.AWAITING_APPROVAL)
        self.assertEqual(len(v_u.media_ids), 1)
        exported = self.db.export_memory_and_archive()
        self.assertEqual(exported["schema_version"], SCHEMA_VERSION)

    # ---- Scenario 12: End-to-end test channel publish + reactions tracking ----

    async def test_12_test_channel_publish_and_reaction_counts(self) -> None:
        self.providers.next_text = "Короткий пост под одно фото (<= 1024 символов).\n\n🔩 #25летСтройки #Revit"
        post, _v1, _w = await self.service.create_autonomous_post(self.owner_id, "Тест-канал")
        self.providers.vision_sequence = [
            VisionResult(approved=True, issues=[], improved_prompt=None, model="gpt-6.1-terra", cost_usd=0.01)
        ]
        upd, v2, _m, _iss, _w = await self.service.generate_illustration(self.owner_id, post.id)
        self.assertEqual(classify_delivery_mode(v2.text, ["photo"]), DeliveryMode.SINGLE_PHOTO_CAPTION)

        # Isolated test channel delivery (R01, R19)
        test_out = await self.publisher.publish_to_test_channel(upd.id, expected_version_id=v2.id)
        self.assertTrue(test_out.published)
        self.assertEqual(self.sender.sent[0][1], self.config.test_channel_id)
        self.assertEqual(test_out.delivery_mode, DeliveryMode.SINGLE_PHOTO_CAPTION)
        self.assertEqual(self.db.get_post(upd.id).status, PostStatus.AWAITING_APPROVAL)  # type: ignore[union-attr]

        # Approved main channel delivery + reaction counts
        self.service.approve_post(
            self.owner_id, upd.id, v2.id, target_channel=self.config.channel_id
        )
        out = await self.publisher.publish_approved_post(upd.id, expected_version_id=v2.id)
        self.assertTrue(out.published)
        self.assertEqual(self.sender.sent[-1][1], self.config.channel_id)
        self.assertEqual(out.delivery_mode, DeliveryMode.SINGLE_PHOTO_CAPTION)

        msg_id = out.post.published_text_message_id
        assert msg_id is not None
        self.publisher.record_reaction_count_update(msg_id, {"👍": 5, "🔥": 2})
        reloaded = self.db.get_post(upd.id)
        assert reloaded is not None
        self.assertEqual(reloaded.reactions_json, {"👍": 5, "🔥": 2})

    def test_13_baseline_profile_separation_and_bot_keyboards(self) -> None:
        from editorial.bot import main_menu_keyboard, post_card_keyboard

        self.config.profile_path.write_text(
            json.dumps(
                {
                    "channel_name": "25 лет стройки",
                    "baseline_rules": ["Использовать «мы» про свой дом"],
                    "unfinished_threads": ["Связка Revit и ИИ"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.memory.reload_baseline_profile()
        self.memory.record_author_instruction("Запомни на будущее: избегай канцеляризмов.")
        ctx = self.memory.build_prompt_context()
        self.assertIn("Базовый редакционный профиль", ctx)
        self.assertIn("Накопленные редакционные предпочтения автора", ctx)
        self.assertIn("Использовать «мы» про свой дом", ctx)
        self.assertIn("избегай канцеляризмов", ctx)

        menu = main_menu_keyboard()
        self.assertEqual(len(menu.inline_keyboard), 3)
        post = self.db.create_post("Тест кнопок", "autonomous", status=PostStatus.AWAITING_APPROVAL)
        ver = self.db.create_version(post.id, "Текст", [], "autonomous")
        kb = post_card_keyboard(post, ver, has_test_channel=True)
        callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertIn(f"ed:approve:{post.id}:{ver.id}", callbacks)
        self.assertIn(f"ed:pubtest:{post.id}:{ver.id}", callbacks)
        self.assertIn(f"ed:ext:{post.id}:{ver.id}:nano_banana", callbacks)
        self.assertIn(f"ed:ext:{post.id}:{ver.id}:google_flow", callbacks)

    async def test_14_main_channel_gate_and_same_channel_rejection(self) -> None:
        # R01: TEST_CHANNEL_ID == CHANNEL_ID must fail immediately
        with self.assertRaises(ValueError):
            EditorialConfig(
                bot_token="T",
                owner_tg_id=self.owner_id,
                channel_id="@stroyka_25let",
                test_channel_id="@stroyka_25let",
                openai_api_key="sk-test",
                data_dir=self.root / "data2",
            )

        # R01: Default allow_main_channel_publish=False blocks main channel but allows isolated test send
        safe_cfg = EditorialConfig(
            bot_token="T",
            owner_tg_id=self.owner_id,
            channel_id="@stroyka_25let",
            test_channel_id="-100999000111",
            openai_api_key="sk-test",
            data_dir=self.config.data_dir,
        )
        self.assertFalse(safe_cfg.allow_main_channel_publish)
        safe_pub = ChannelPublisher(safe_cfg, self.db, self.sender)
        p, v, _ = await self.service.create_autonomous_post(self.owner_id, "Гейт")
        self.service.approve_post(self.owner_id, p.id, v.id, target_channel=safe_cfg.channel_id)
        with self.assertRaises(PermissionError):
            await safe_pub.publish_approved_post(p.id, v.id)
        self.assertFalse(self.sender.sent)

        # Isolated test channel works without changing status or archive
        test_out = await safe_pub.publish_to_test_channel(p.id, v.id)
        self.assertTrue(test_out.published)
        self.assertEqual(self.db.get_post(p.id).status, PostStatus.APPROVED)  # type: ignore[union-attr]

    async def test_15_manual_reconcile_delivery_unknown_and_channel_scoped_reactions(self) -> None:
        # R02: Only explicit manual resolve leaves DELIVERY_UNKNOWN
        p, v, _ = await self.service.create_autonomous_post(self.owner_id, "Сверка")
        self.service.approve_post(self.owner_id, p.id, v.id)
        self.sender.fail_on_text = TimeoutError("lost packet")
        out = await self.publisher.publish_approved_post(p.id, v.id)
        self.assertEqual(out.post.status, PostStatus.DELIVERY_UNKNOWN)

        with self.assertRaises(ValueError):
            self.service.reject_post(self.owner_id, p.id)

        # Resolve as NOT delivered -> returns to AWAITING_APPROVAL with approval cleared
        resolved = self.service.resolve_delivery_unknown(self.owner_id, p.id, delivered=False)
        self.assertEqual(resolved.status, PostStatus.AWAITING_APPROVAL)
        self.assertIsNone(self.db.get_version(v.id).approved_at)  # type: ignore[union-attr]

        # Re-approve and publish, then verify channel-scoped reactions (R08)
        self.sender.fail_on_text = None
        self.service.approve_post(self.owner_id, p.id, v.id)
        pub_out = await self.publisher.publish_approved_post(p.id, v.id)
        mid = pub_out.post.published_text_message_id
        assert mid is not None
        # Reaction from ANOTHER channel with same message_id must be ignored!
        self.publisher.record_reaction_count_update(mid, {"🔥": 9}, channel_id="-100other")
        self.assertEqual(self.db.get_post(p.id).reactions_json, {})  # type: ignore[union-attr]
        # Reaction from the actual channel updates accurately
        self.publisher.record_reaction_count_update(mid, {"🔥": 4}, channel_id=self.config.channel_id)
        self.assertEqual(self.db.get_post(p.id).reactions_json, {"🔥": 4})  # type: ignore[union-attr]

    async def test_16_photo_without_caption_sources_backup_rotation_and_no_charge_error(self) -> None:
        # R10: Photo without caption sends actual image bytes to multimodal text_provider
        photo = self.config.media_dir / "site.jpg"
        photo.write_bytes(b"\xff\xd8\xffREAL_SITE_PHOTO")
        p, v, _ = await self.service.create_initiative_post(
            self.owner_id, "", user_media=[(str(photo), "photo", "TG_PHOTO_1")]
        )
        self.assertEqual(v.version_no, 1)
        self.assertEqual(self.providers.last_image_bytes_list, [b"\xff\xd8\xffREAL_SITE_PHOTO"])

        # R10: Sources returned by SearchProvider are persisted in memory_items(category='source')
        p_auto, _va, _ = await self.service.create_autonomous_post(self.owner_id, "Источники")
        sources = self.db.get_memory_items(scope="post_only", category="source", post_id=p_auto.id)
        self.assertEqual(len(sources), 1)
        self.assertIn("https://example.org/sp63", sources[0]["content"])

        # R09: ConfirmedNoChargeError releases reserve (does NOT inflate spend)
        before_spend = self.budget.get_summary()["monthly_spend_usd"]
        orig_gen = self.providers.generate

        async def bad_request(*args, **kwargs):
            raise ConfirmedNoChargeError("HTTP 400 invalid model")

        self.providers.generate = bad_request  # type: ignore[method-assign]
        try:
            with self.assertRaises(ConfirmedNoChargeError):
                await self.service.revise_post_text(self.owner_id, p_auto.id, "Правка")
        finally:
            self.providers.generate = orig_gen  # type: ignore[method-assign]
        self.assertEqual(self.budget.get_summary()["monthly_spend_usd"], before_spend)

        # R10: Periodic backup creates snapshot and respects interval + rotation
        t0 = datetime(2026, 12, 16, 10, 0, tzinfo=self.config.tz)
        b1 = self.publisher.maybe_run_periodic_backup(now=t0)
        self.assertIsNotNone(b1)
        self.assertTrue(b1.is_file())  # type: ignore[union-attr]
        # Within 24h interval -> skipped
        self.assertIsNone(self.publisher.maybe_run_periodic_backup(now=t0 + timedelta(hours=2)))
        # After 25h -> creates new backup
        b2 = self.publisher.maybe_run_periodic_backup(now=t0 + timedelta(hours=25))
        self.assertIsNotNone(b2)
        self.assertNotEqual(b1, b2)

        # R10: Missing editorial_profile.json sets explicit warning flag
        self.assertFalse(self.memory.profile_loaded_from_file)

    async def test_17_reopen_from_queue_reconcile_buttons_and_scheduler_concurrency(self) -> None:
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from editorial.bot import build_editorial_router

        bot_mock = AsyncMock()
        router = build_editorial_router(
            config=self.config,
            db=self.db,
            memory=self.memory,
            budget=self.budget,
            service=self.service,
            publisher=self.publisher,
            providers=self.providers,
            bot=bot_mock,
        )

        # Create 2 posts: p_sched is due for scheduler, p_edit is being edited in background
        p_sched, v_sched, _ = await self.service.create_autonomous_post(self.owner_id, "Выход по плану")
        p_edit, v_edit, _ = await self.service.create_autonomous_post(self.owner_id, "В правке")
        due = datetime.now(self.config.tz) + timedelta(minutes=10)
        self.service.approve_post(self.owner_id, p_sched.id, v_sched.id, scheduled_at=due.isoformat())
        self.service.approve_post(self.owner_id, p_edit.id, v_edit.id, scheduled_at=due.isoformat())

        started, release = asyncio.Event(), asyncio.Event()
        orig_gen = self.providers.generate

        async def slow_gen(*args, **kwargs):
            started.set()
            await release.wait()
            return await orig_gen(*args, **kwargs)

        self.providers.generate = slow_gen  # type: ignore[method-assign]
        edit_task = asyncio.create_task(
            self.service.revise_post_text(self.owner_id, p_edit.id, "Сократи на абзац")
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            # Scheduler runs concurrently: publishes p_sched, skips p_edit (editing in progress)
            sched_res = await self.publisher.process_due_schedules(now=due)
            self.assertEqual(sched_res["published"], [p_sched.id])
        finally:
            release.set()
            await edit_task
            self.providers.generate = orig_gen  # type: ignore[method-assign]

        self.assertEqual(self.db.get_post(p_sched.id).status, PostStatus.PUBLISHED)  # type: ignore[union-attr]
        self.assertEqual(self.db.get_post(p_edit.id).status, PostStatus.AWAITING_APPROVAL)  # type: ignore[union-attr]

        # Re-open post card from queue via ed:open:<post_id> in owner private chat (R10)
        cb = SimpleNamespace(
            data=f"ed:open:{p_edit.id}",
            from_user=SimpleNamespace(id=self.owner_id),
            message=SimpleNamespace(chat=SimpleNamespace(id=self.owner_id, type="private")),
            answer=AsyncMock(),
        )
        await router.callback_query.handlers[0].callback(cb)
        self.assertGreaterEqual(bot_mock.send_message.await_count, 2)

    async def test_18_getchat_check_attempt_bound_reconcile_and_scheduler_isolation(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from editorial.bot import post_card_keyboard, verify_distinct_channels_via_telegram

        # R12: getChat detects same numeric ID even when string aliases differ
        same_bot = AsyncMock()
        same_bot.get_chat.side_effect = [
            SimpleNamespace(id=-100123456),
            SimpleNamespace(id=-100123456),
        ]
        with self.assertRaises(RuntimeError):
            await verify_distinct_channels_via_telegram(same_bot, self.config)

        # R13: Main publish buttons hidden when allow_main_publish=False
        p, v, _ = await self.service.create_autonomous_post(self.owner_id, "Кнопки теста")
        kb_safe = post_card_keyboard(p, v, has_test_channel=True, allow_main_publish=False)
        cbs = [btn.callback_data for row in kb_safe.inline_keyboard for btn in row]
        self.assertNotIn(f"ed:approve:{p.id}:{v.id}", cbs)
        self.assertNotIn(f"ed:pubnow:{p.id}:{v.id}", cbs)
        self.assertIn(f"ed:pubtest:{p.id}:{v.id}", cbs)

        # Rec #2: Stale reconciliation attempt_id is rejected
        self.service.approve_post(self.owner_id, p.id, v.id)
        self.sender.fail_on_text = TimeoutError()
        await self.publisher.publish_approved_post(p.id, v.id)
        self.sender.fail_on_text = None
        with self.assertRaises(ValueError) as cm:
            self.service.resolve_delivery_unknown(
                self.owner_id, p.id, delivered=True, expected_attempt_id="stale999"
            )
        self.assertIn("STALE_DELIVERY_ATTEMPT", str(cm.exception))

        # Rec #1: One failing post in process_due_schedules does NOT block the next valid post
        p_bad, v_bad, _ = await self.service.create_autonomous_post(self.owner_id, "Битый файл")
        bad_img = self.root / "bad_due.jpg"
        bad_img.write_bytes(b"orig")
        _, v_bad, _ = self.service.attach_user_media(self.owner_id, p_bad.id, str(bad_img), "photo")
        p_ok, v_ok, _ = await self.service.create_autonomous_post(self.owner_id, "Валидный пост")
        due = datetime.now(self.config.tz) + timedelta(minutes=5)
        self.service.approve_post(self.owner_id, p_bad.id, v_bad.id, scheduled_at=due.isoformat())
        self.service.approve_post(self.owner_id, p_ok.id, v_ok.id, scheduled_at=due.isoformat())
        bad_img.write_bytes(b"corrupted")  # triggers MEDIA_INTEGRITY_ERROR on p_bad

        res = await self.publisher.process_due_schedules(now=due)
        self.assertEqual(res["published"], [p_ok.id])
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["errors"][0][0], p_bad.id)

    async def test_19_field_fixes_citations_vision_json_slash_guard_and_auto_topic(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from editorial.bot import build_editorial_router
        from editorial.providers import _parse_vision_json, strip_inline_citations

        # 1. Strip OpenAI web_search markdown citations while preserving paragraphs
        dirty = (
            "Защитный слой бетона нужен для защиты арматуры. "
            "([concrete.org](https://www.concrete.org/test.pdf?utm_source=openai#page=6))\n\n"
            "Второй абзац со ссылкой [site.ru](https://example.org/a) и хвостом."
        )
        cleaned = strip_inline_citations(dirty)
        self.assertNotIn("concrete.org", cleaned)
        self.assertNotIn("http", cleaned)
        self.assertIn("Защитный слой бетона нужен для защиты арматуры.\n\nВторой абзац со ссылкой и хвостом.", cleaned)

        # 2. Vision JSON parser handles fenced JSON and truncated/empty output gracefully
        fenced = '```json\n{"approved": true, "issues": [], "improved_prompt": null}\n```'
        self.assertTrue(_parse_vision_json(fenced)["approved"])
        broken = _parse_vision_json('{"approved":false,"issues":["обрезано')
        self.assertFalse(broken["approved"])
        self.assertNotIn("Non-JSON verdict", broken["issues"][0])

        # 3. Autonomous post without topic_hint derives readable topic & strips citations
        self.providers.next_text = (
            "Защитный слой бетона на площадке.\n\n"
            "Важная деталь ([concrete.org](https://concrete.org/1.pdf?utm_source=openai))."
        )
        p_auto, v_auto, _ = await self.service.create_autonomous_post(self.owner_id)
        self.assertEqual(p_auto.topic, "Защитный слой бетона на площадке.")
        self.assertNotIn("concrete.org", v_auto.text)

        # 4. Unknown slash commands never trigger paid post generation
        bot_mock = AsyncMock()
        router = build_editorial_router(
            config=self.config,
            db=self.db,
            memory=self.memory,
            budget=self.budget,
            service=self.service,
            publisher=self.publisher,
            providers=self.providers,
            bot=bot_mock,
        )
        before_posts = len(self.db.list_posts(limit=50))
        slash_msg = SimpleNamespace(
            text="/memory",
            caption=None,
            voice=None,
            photo=None,
            video=None,
            from_user=SimpleNamespace(id=self.owner_id),
            chat=SimpleNamespace(id=self.owner_id, type="private"),
            answer=AsyncMock(),
        )
        # Last message handler is on_owner_input
        await router.message.handlers[-1].callback(slash_msg)
        self.assertEqual(len(self.db.list_posts(limit=50)), before_posts)
        slash_msg.answer.assert_awaited()

    async def test_20_strict_editor_topic_options_and_gemini_nano_banana(self) -> None:
        from dataclasses import replace
        from editorial.bot import post_card_keyboard
        from editorial.providers import ImageResult, _extract_gemini_image_bytes

        # 1. Strict second-pass editor runs when enabled
        strict_cfg = replace(
            self.config,
            enable_strict_editor=True,
            gemini_api_key="AIza-fake-test",
            gemini_image_model="gemini-nano-banana-2.1",
        )

        class FakeGeminiImg:
            def __init__(self) -> None:
                self.calls = 0

            async def generate_image(self, prompt: str, high_quality: bool = False) -> ImageResult:
                self.calls += 1
                return ImageResult(
                    image_bytes=b"\x89PNG\r\n\x1a\nfake-nano-banana",
                    model="gemini-nano-banana-2.1",
                    cost_usd=0.08,
                )

        gem = FakeGeminiImg()
        strict_svc = EditorialService(
            config=strict_cfg,
            db=self.db,
            memory=self.memory,
            budget=self.budget,
            text_provider=self.providers,
            image_provider=self.providers,
            vision_provider=self.providers,
            speech_provider=self.providers,
            search_provider=self.providers,
            gemini_image_provider=gem,
        )

        # 2. 3-topic selector parses 3 structured options
        self.providers.next_text = (
            "ТЕМА 1: Ошибки примыкания монолита | Что не видно в 3D-модели\n"
            "ТЕМА 2: Revit и ИИ на реальном проекте КР | Продолжение #25\n"
            "ТЕМА 3: Приёмка арматуры перед заливкой | Четыре точки контроля"
        )
        options, _w = await strict_svc.propose_topic_options(self.owner_id)
        self.assertEqual(len(options), 3)
        self.assertEqual(options[1][0], "Revit и ИИ на реальном проекте КР")

        # 3. Strict editor invokes second text pass on autonomous draft
        self.providers.next_text = "Живой отполированный пост без воды и канцелярщины, длиной больше восьмидесяти символов для проверки второго прохода."
        before_gen = len(self.providers.text_calls)
        p, v, _ = await strict_svc.create_autonomous_post(self.owner_id, topic_hint="Тест редактора")
        self.assertEqual(len(self.providers.text_calls), before_gen + 1)
        self.assertIn("Живой отполированный пост", v.text)

        # 4. Nano Banana direct image generation + Vision review + PNG detection
        self.providers.vision_sequence = [
            VisionResult(approved=True, issues=[], improved_prompt=None, model="gpt-6.3-astra", cost_usd=0.02)
        ]
        upd, v2, media, issues, _ = await strict_svc.generate_illustration(
            self.owner_id, p.id, provider_name="gemini"
        )
        self.assertEqual(gem.calls, 1)
        self.assertEqual(media.source_type, "gemini")
        self.assertEqual(media.model_used, "gemini-nano-banana-2.1")
        self.assertTrue(media.file_path.endswith(".png"))
        self.assertEqual(issues, [])

        # Keyboard shows direct Nano Banana button when GEMINI_API_KEY is configured
        kb = post_card_keyboard(upd, v2, has_test_channel=True, has_gemini_image=True)
        cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertIn(f"ed:img_nb:{upd.id}:{v2.id}", cbs)

        # Gemini REST extractor handles both output_image and outputs[] formats
        import base64
        sample = base64.b64encode(b"img-bytes").decode("ascii")
        self.assertEqual(_extract_gemini_image_bytes({"output_image": {"data": sample}}), b"img-bytes")
        self.assertEqual(
            _extract_gemini_image_bytes({"outputs": [{"type": "image", "data": sample}]}),
            b"img-bytes",
        )


if __name__ == "__main__":
    unittest.main()
