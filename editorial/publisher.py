"""Safe Telegram channel publisher: unconditional main gate (R12), versioned partial media (R15), isolated scheduler."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from pathlib import Path
from typing import Any, Protocol

from .config import EditorialConfig
from .db import EditorialDB
from .memory import extract_tags
from .models import (
    DeliveryMode,
    MediaRecord,
    PostRecord,
    PostStatus,
    TELEGRAM_MESSAGE_LIMIT,
    classify_delivery_mode,
)

logger = logging.getLogger("editorial.publisher")


class TelegramSender(Protocol):
    async def send_text(self, chat_id: str, text: str) -> int: ...

    async def send_photo(
        self, chat_id: str, media: MediaRecord, caption: str | None = None
    ) -> int: ...

    async def send_video(
        self, chat_id: str, media: MediaRecord, caption: str | None = None
    ) -> int: ...

    async def send_media_group(
        self, chat_id: str, media_items: list[MediaRecord], caption: str | None = None
    ) -> list[int]: ...


@dataclass(frozen=True)
class PublishOutcome:
    post: PostRecord
    delivery_mode: DeliveryMode
    published: bool
    duplicate_skipped: bool = False
    error: str | None = None
    test_message_ids: list[int] | None = None


class ChannelPublisher:
    """Executes ONLY owner-approved posts and enforces anti-duplicate, integrity & channel locks."""

    def __init__(self, config: EditorialConfig, db: EditorialDB, sender: TelegramSender):
        self.config = config
        self.db = db
        self.sender = sender

    async def _send_by_mode(
        self,
        chat_id: str,
        mode: DeliveryMode,
        text: str,
        media_items: list[MediaRecord],
        *,
        existing_media_ids: list[int] | None = None,
        on_media_sent: Any = None,
    ) -> tuple[list[int], int | None]:
        media_msg_ids: list[int] = list(existing_media_ids or [])
        text_msg_id: int | None = None

        if mode == DeliveryMode.TEXT_ONLY:
            text_msg_id = await self.sender.send_text(chat_id, text)
        elif mode == DeliveryMode.SINGLE_PHOTO_CAPTION:
            mid = await self.sender.send_photo(chat_id, media_items[0], caption=text)
            media_msg_ids = [mid]
            text_msg_id = mid
        elif mode == DeliveryMode.SINGLE_VIDEO_CAPTION:
            mid = await self.sender.send_video(chat_id, media_items[0], caption=text)
            media_msg_ids = [mid]
            text_msg_id = mid
        elif mode == DeliveryMode.MEDIA_GROUP_CAPTION:
            media_msg_ids = await self.sender.send_media_group(chat_id, media_items, caption=text)
            text_msg_id = media_msg_ids[0] if media_msg_ids else None
        elif mode == DeliveryMode.MEDIA_THEN_TEXT:
            if not media_msg_ids:
                if len(media_items) == 1:
                    if media_items[0].media_type == "video":
                        mid = await self.sender.send_video(chat_id, media_items[0], caption=None)
                    else:
                        mid = await self.sender.send_photo(chat_id, media_items[0], caption=None)
                    media_msg_ids = [mid]
                else:
                    media_msg_ids = await self.sender.send_media_group(
                        chat_id, media_items, caption=None
                    )
                if on_media_sent is not None:
                    on_media_sent(media_msg_ids)
            text_msg_id = await self.sender.send_text(chat_id, text)
        return media_msg_ids, text_msg_id

    async def publish_to_test_channel(
        self, post_id: int, expected_version_id: int | None = None
    ) -> PublishOutcome:
        """Isolated test delivery (R01, R12): never touches approval, schedule, status or archive."""
        test_channel = self.config.test_channel_id
        if not test_channel:
            raise ValueError("TEST_CHANNEL_ID не настроен.")
        if test_channel.strip().lower() == self.config.channel_id.strip().lower():
            raise ValueError("TEST_CHANNEL_ID не может совпадать с основным каналом.")

        post = self.db.get_post(post_id)
        if not post:
            raise ValueError(f"Post {post_id} not found")
        version_id = expected_version_id or post.active_version_id
        if version_id is None or version_id != post.active_version_id:
            raise ValueError("STALE_VERSION")

        version = self.db.get_version(version_id)
        if not version:
            raise ValueError("VERSION_NOT_FOUND")

        self.db.verify_version_integrity(post_id, version_id)

        media_items = self.db.get_media_ordered(version.media_ids)
        mode = classify_delivery_mode(version.text, [m.media_type for m in media_items])
        if mode == DeliveryMode.TOO_LONG:
            raise ValueError(
                f"Текст превышает {TELEGRAM_MESSAGE_LIMIT} символов и не может быть отправлен."
            )

        media_ids, text_id = await self._send_by_mode(test_channel, mode, version.text, media_items)
        all_ids = list(media_ids)
        if text_id is not None and text_id not in all_ids:
            all_ids.append(text_id)
        latest = self.db.get_post(post_id) or post
        return PublishOutcome(
            post=latest,
            delivery_mode=mode,
            published=True,
            test_message_ids=all_ids,
        )

    async def publish_approved_post(
        self,
        post_id: int,
        expected_version_id: int | None = None,
        override_channel: str | None = None,
    ) -> PublishOutcome:
        # R12: Unconditionally block ALL production publishing when ALLOW_MAIN_CHANNEL_PUBLISH=false!
        if not self.config.allow_main_channel_publish:
            raise PermissionError(
                "Производственная публикация отключена (ALLOW_MAIN_CHANNEL_PUBLISH=false). "
                "Для проверок используйте изолированную отправку в тестовый канал."
            )

        post = self.db.get_post(post_id)
        if not post:
            raise ValueError(f"Post {post_id} not found")

        if post.status == PostStatus.PUBLISHED:
            return PublishOutcome(
                post=post,
                delivery_mode=DeliveryMode.TEXT_ONLY,
                published=False,
                duplicate_skipped=True,
            )

        if post.status in (PostStatus.PUBLISHING, PostStatus.DELIVERY_UNKNOWN):
            return PublishOutcome(
                post=post,
                delivery_mode=DeliveryMode.TEXT_ONLY,
                published=False,
                duplicate_skipped=True,
                error=f"Публикация заблокирована в статусе {post.status} (автоповтор запрещён).",
            )

        if post.active_op_id is not None:
            return PublishOutcome(
                post=post,
                delivery_mode=DeliveryMode.TEXT_ONLY,
                published=False,
                duplicate_skipped=True,
                error="Пост сейчас редактируется — публикация приостановлена.",
            )

        version_id = expected_version_id or post.active_version_id
        if version_id is None or version_id != post.active_version_id:
            raise ValueError("STALE_VERSION")

        version = self.db.get_version(version_id)
        if not version or not version.approved_at or version.approved_by_tg_id != self.config.owner_tg_id:
            raise PermissionError("Публикация без действующего утверждения владельца запрещена.")

        # R03 + R12: Approved target must match post target, no override allowed, and must match
        # active CHANNEL_ID (changing CHANNEL_ID invalidates old approvals).
        approved_channel = version.approved_target_channel
        if not approved_channel or approved_channel != post.target_channel:
            raise PermissionError("Целевой канал не совпадает с утверждённым.")
        if override_channel is not None and override_channel != approved_channel:
            raise PermissionError(
                f"Переопределение утверждённого канала запрещено "
                f"(утверждён {approved_channel}, запрошен {override_channel})."
            )
        if (
            approved_channel.strip().lower() != self.config.channel_id.strip().lower()
            and (
                not self.config.test_channel_id
                or approved_channel.strip().lower() != self.config.test_channel_id.strip().lower()
            )
        ):
            self.db.update_post_status(
                post_id,
                str(PostStatus.AWAITING_APPROVAL),
                delivery_error=(
                    f"Канал утверждения ({approved_channel}) не совпадает с текущей конфигурацией "
                    f"({self.config.channel_id}); требуется новое утверждение."
                ),
                clear_schedule=True,
            )
            raise PermissionError("APPROVED_CHANNEL_CONFIG_MISMATCH")

        if (version.approved_scheduled_at or "") != (post.scheduled_at or ""):
            raise ValueError("APPROVED_SCHEDULE_MISMATCH")

        # R04: Verify live bytes on disk of every attached media file right before sending.
        try:
            current_media_sha = self.db.verify_version_integrity(post_id, version_id)
        except ValueError as exc:
            self.db.update_post_status(
                post_id,
                str(PostStatus.AWAITING_APPROVAL),
                delivery_error=f"Нарушена целостность утверждённых медиа ({exc}); требуется новое утверждение.",
                clear_schedule=True,
            )
            raise ValueError(f"MEDIA_INTEGRITY_ERROR:{exc}") from exc

        # R15: Partial delivery media IDs are bound to a specific version & media checksum!
        # Never reuse old partial delivery IDs for a different version or changed media set!
        if post.published_media_ids:
            if (
                post.published_media_version_id != version_id
                or post.published_media_sha256 != current_media_sha
            ):
                self.db.update_post_status(
                    post_id,
                    str(PostStatus.AWAITING_APPROVAL),
                    delivery_error=(
                        f"Пост содержит след частичной отправки медиа {post.published_media_ids} "
                        f"от другой версии (v_id={post.published_media_version_id}). "
                        "Требуется ручная сверка/очистка перед повторной отправкой."
                    ),
                    clear_schedule=True,
                )
                raise ValueError("PARTIAL_DELIVERY_MEDIA_MISMATCH")

        media_items = self.db.get_media_ordered(version.media_ids)
        mode = classify_delivery_mode(version.text, [m.media_type for m in media_items])
        if mode == DeliveryMode.TOO_LONG:
            raise ValueError(
                f"Текст превышает {TELEGRAM_MESSAGE_LIMIT} символов и не может быть опубликован."
            )

        attempt_id = self.db.try_claim_publishing(post_id, version_id, approved_channel)
        if attempt_id is None:
            latest = self.db.get_post(post_id) or post
            return PublishOutcome(
                post=latest,
                delivery_mode=mode,
                published=False,
                duplicate_skipped=True,
                error="Пост уже взят в публикацию, редактируется или изменён.",
            )

        media_msg_ids: list[int] = list(post.published_media_ids)
        text_msg_id: int | None = post.published_text_message_id

        def _persist_media(ids: list[int]) -> None:
            nonlocal media_msg_ids
            media_msg_ids = list(ids)
            self.db.record_media_sent(
                post_id,
                media_msg_ids,
                version_id=version_id,
                media_sha256=current_media_sha,
            )

        try:
            media_msg_ids, text_msg_id = await self._send_by_mode(
                approved_channel,
                mode,
                version.text,
                media_items,
                existing_media_ids=media_msg_ids,
                on_media_sent=_persist_media,
            )
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            if media_msg_ids:
                err_msg = f"MEDIA_SENT({media_msg_ids}); TEXT_STEP_ERROR: {err_msg}"
            updated = self.db.update_post_status(
                post_id, str(PostStatus.DELIVERY_UNKNOWN), delivery_error=err_msg
            )
            return PublishOutcome(
                post=updated,
                delivery_mode=mode,
                published=False,
                error=err_msg,
            )

        updated = self.db.mark_published(
            post_id=post_id,
            channel_id=approved_channel,
            media_message_ids=media_msg_ids,
            text_message_id=text_msg_id,
            published_text=version.text,
            tags=extract_tags(version.text),
        )
        return PublishOutcome(post=updated, delivery_mode=mode, published=True)

    async def process_due_schedules(
        self, now: datetime | None = None
    ) -> dict[str, list[Any]]:
        """Process each scheduled post independently so one error never blocks others or backups."""
        tz = self.config.tz
        current = (now or datetime.now(tz)).astimezone(tz)
        max_late = timedelta(minutes=self.config.late_publish_window_minutes)

        published_ids: list[int] = []
        overdue_ids: list[int] = []
        unknown_ids: list[int] = []
        errors: list[tuple[int, str]] = []

        # R12: If production publishing is disabled, do NOT send anything from production queue.
        if not self.config.allow_main_channel_publish:
            return {
                "published": published_ids,
                "overdue_held": overdue_ids,
                "delivery_unknown": unknown_ids,
                "errors": errors,
            }

        scheduled = self.db.list_posts(statuses=[str(PostStatus.SCHEDULED)], limit=50)
        for post in reversed(scheduled):
            try:
                if not post.scheduled_at or post.active_op_id is not None:
                    continue
                sched_dt = datetime.fromisoformat(post.scheduled_at)
                if sched_dt.tzinfo is None:
                    sched_dt = sched_dt.replace(tzinfo=tz)
                else:
                    sched_dt = sched_dt.astimezone(tz)

                if sched_dt > current:
                    continue

                if current - sched_dt > max_late:
                    self.db.update_post_status(
                        post.id,
                        str(PostStatus.AWAITING_APPROVAL),
                        delivery_error=(
                            f"Слот {post.scheduled_at} пропущен более чем на "
                            f"{self.config.late_publish_window_minutes} мин. Подтвердите выход или перенос."
                        ),
                        clear_schedule=True,
                    )
                    overdue_ids.append(post.id)
                    continue

                outcome = await self.publish_approved_post(
                    post.id, expected_version_id=post.active_version_id
                )
                if outcome.published:
                    published_ids.append(post.id)
                elif outcome.post.status == PostStatus.DELIVERY_UNKNOWN:
                    unknown_ids.append(post.id)
            except Exception as exc:
                logger.warning("Scheduled post #%s failed: %s", post.id, exc)
                errors.append((post.id, str(exc)))

        return {
            "published": published_ids,
            "overdue_held": overdue_ids,
            "delivery_unknown": unknown_ids,
            "errors": errors,
        }

    def maybe_run_periodic_backup(self, now: datetime | None = None) -> Path | None:
        """Execute scheduled SQLite Backup API snapshot and rotate old backups (R10)."""
        current = now or datetime.now(self.config.tz)
        last_raw = self.db.get_setting("last_backup_at")
        if last_raw:
            try:
                last_dt = datetime.fromisoformat(last_raw)
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=self.config.tz)
                if current - last_dt < timedelta(hours=self.config.backup_interval_hours):
                    return None
            except ValueError:
                pass
        stamp = current.strftime("%Y%m%d_%H%M%S")
        dest = self.config.backups_dir / f"editorial_{stamp}.db"
        self.db.backup_to(dest)
        self.db.set_setting("last_backup_at", current.isoformat())

        keep = max(1, self.config.backup_keep_count)
        backups = sorted(self.config.backups_dir.glob("editorial_*.db"))
        for stale in backups[:-keep]:
            try:
                stale.unlink()
            except OSError:
                pass
        return dest

    def record_reaction_count_update(
        self,
        channel_message_id: int,
        reaction_counts: dict[str, int],
        *,
        channel_id: str | None = None,
    ) -> int:
        return self.db.update_message_reactions(
            channel_message_id, reaction_counts, channel_id=channel_id
        )
