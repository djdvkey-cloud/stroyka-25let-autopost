"""Safe Telegram channel publisher: long posts (>1024), partial-send protection, DELIVERY_UNKNOWN."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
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


class AmbiguousDeliveryError(RuntimeError):
    """Network/timeout error where Telegram delivery state cannot be proven safely."""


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


class ChannelPublisher:
    """Executes ONLY owner-approved posts and enforces anti-duplicate & DELIVERY_UNKNOWN rules."""

    def __init__(self, config: EditorialConfig, db: EditorialDB, sender: TelegramSender):
        self.config = config
        self.db = db
        self.sender = sender

    async def publish_approved_post(
        self,
        post_id: int,
        expected_version_id: int | None = None,
        override_channel: str | None = None,
    ) -> PublishOutcome:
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

        version_id = expected_version_id or post.active_version_id
        if version_id is None or version_id != post.active_version_id:
            raise ValueError("STALE_VERSION")

        version = self.db.get_version(version_id)
        if not version or not version.approved_at or version.approved_by_tg_id != self.config.owner_tg_id:
            raise PermissionError("Публикация без действующего утверждения владельца запрещена.")

        media_items = self.db.get_media_ordered(version.media_ids)
        mode = classify_delivery_mode(version.text, [m.media_type for m in media_items])
        if mode == DeliveryMode.TOO_LONG:
            raise ValueError(
                f"Текст превышает {TELEGRAM_MESSAGE_LIMIT} символов и не может быть опубликован."
            )

        # Atomic SQLite claim prevents duplicate sends on repeated clicks or concurrent ticks.
        if not self.db.try_claim_publishing(post_id, version_id):
            latest = self.db.get_post(post_id) or post
            return PublishOutcome(
                post=latest,
                delivery_mode=mode,
                published=False,
                duplicate_skipped=True,
                error="Пост уже взят в публикацию или изменён.",
            )

        chat_id = override_channel or version.approved_target_channel or post.target_channel or self.config.channel_id
        media_msg_ids: list[int] = list(post.published_media_ids)
        text_msg_id: int | None = post.published_text_message_id

        try:
            if mode == DeliveryMode.TEXT_ONLY:
                text_msg_id = await self.sender.send_text(chat_id, version.text)
            elif mode == DeliveryMode.SINGLE_PHOTO_CAPTION:
                mid = await self.sender.send_photo(chat_id, media_items[0], caption=version.text)
                media_msg_ids = [mid]
                text_msg_id = mid
            elif mode == DeliveryMode.SINGLE_VIDEO_CAPTION:
                mid = await self.sender.send_video(chat_id, media_items[0], caption=version.text)
                media_msg_ids = [mid]
                text_msg_id = mid
            elif mode == DeliveryMode.MEDIA_GROUP_CAPTION:
                media_msg_ids = await self.sender.send_media_group(
                    chat_id, media_items, caption=version.text
                )
                text_msg_id = media_msg_ids[0] if media_msg_ids else None
            elif mode == DeliveryMode.MEDIA_THEN_TEXT:
                # Step 1: send media only if not already recorded in DB (guards partial sends)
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
                    # Persist media IDs BEFORE sending separate text message
                    self.db.record_media_sent(post_id, media_msg_ids)

                # Step 2: send full text as separate message
                text_msg_id = await self.sender.send_text(chat_id, version.text)
        except Exception as exc:
            # Any failure after claiming PUBLISHING — especially network/timeout or mid-split crash —
            # moves post to DELIVERY_UNKNOWN so we NEVER auto-duplicate into the channel.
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
            media_message_ids=media_msg_ids,
            text_message_id=text_msg_id,
            published_text=version.text,
            tags=extract_tags(version.text),
        )
        return PublishOutcome(post=updated, delivery_mode=mode, published=True)

    async def process_due_schedules(
        self, now: datetime | None = None
    ) -> dict[str, list[Any]]:
        """Publish on-time scheduled posts; hold posts overdue by > late_publish_window_minutes."""
        tz = self.config.tz
        current = (now or datetime.now(tz)).astimezone(tz)
        max_late = timedelta(minutes=self.config.late_publish_window_minutes)

        published_ids: list[int] = []
        overdue_ids: list[int] = []
        unknown_ids: list[int] = []

        scheduled = self.db.list_posts(statuses=[str(PostStatus.SCHEDULED)], limit=50)
        for post in reversed(scheduled):
            if not post.scheduled_at:
                continue
            sched_dt = datetime.fromisoformat(post.scheduled_at)
            if sched_dt.tzinfo is None:
                sched_dt = sched_dt.replace(tzinfo=tz)
            else:
                sched_dt = sched_dt.astimezone(tz)

            if sched_dt > current:
                continue

            if current - sched_dt > max_late:
                # Overdue by >15 min (e.g. outage overnight) -> do NOT auto-publish silently!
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

            outcome = await self.publish_approved_post(post.id, expected_version_id=post.active_version_id)
            if outcome.published:
                published_ids.append(post.id)
            elif outcome.post.status == PostStatus.DELIVERY_UNKNOWN:
                unknown_ids.append(post.id)

        return {
            "published": published_ids,
            "overdue_held": overdue_ids,
            "delivery_unknown": unknown_ids,
        }

    def record_reaction_count_update(
        self, channel_message_id: int, reaction_counts: dict[str, int]
    ) -> None:
        """Persist Telegram Bot API message_reaction_count updates from day 1."""
        self.db.update_message_reactions(channel_message_id, reaction_counts)
