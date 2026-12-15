"""Domain models, centralized FSM transitions, creation modes and deterministic content hashing."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
import hashlib
import json
from typing import Any


TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_MESSAGE_LIMIT = 4096


class PostStatus(StrEnum):
    IDEA = "IDEA"
    DRAFT = "DRAFT"
    REVIEW = "REVIEW"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    REJECTED = "REJECTED"
    APPROVED = "APPROVED"
    SCHEDULED = "SCHEDULED"
    PUBLISHING = "PUBLISHING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
    DELIVERY_UNKNOWN = "DELIVERY_UNKNOWN"


# Centralized FSM transition matrix enforced inside SQLite transactions (R02).
# PUBLISHED, PUBLISHING and DELIVERY_UNKNOWN are locked against normal edit/reject/approve flows.
# Leaving DELIVERY_UNKNOWN is allowed ONLY via explicit manual reconciliation.
PROTECTED_STATUSES: frozenset[PostStatus] = frozenset(
    {PostStatus.PUBLISHING, PostStatus.PUBLISHED, PostStatus.DELIVERY_UNKNOWN}
)

ALLOWED_FSM_TRANSITIONS: dict[PostStatus, frozenset[PostStatus]] = {
    PostStatus.IDEA: frozenset(
        {PostStatus.DRAFT, PostStatus.AWAITING_APPROVAL, PostStatus.REJECTED, PostStatus.FAILED}
    ),
    PostStatus.DRAFT: frozenset(
        {PostStatus.DRAFT, PostStatus.REVIEW, PostStatus.AWAITING_APPROVAL, PostStatus.REJECTED, PostStatus.FAILED}
    ),
    PostStatus.REVIEW: frozenset(
        {PostStatus.DRAFT, PostStatus.AWAITING_APPROVAL, PostStatus.REJECTED, PostStatus.FAILED}
    ),
    PostStatus.AWAITING_APPROVAL: frozenset(
        {
            PostStatus.DRAFT,
            PostStatus.REVIEW,
            PostStatus.AWAITING_APPROVAL,
            PostStatus.APPROVED,
            PostStatus.SCHEDULED,
            PostStatus.REJECTED,
            PostStatus.FAILED,
        }
    ),
    PostStatus.REJECTED: frozenset({PostStatus.DRAFT, PostStatus.AWAITING_APPROVAL}),
    PostStatus.FAILED: frozenset({PostStatus.DRAFT, PostStatus.AWAITING_APPROVAL, PostStatus.REJECTED}),
    PostStatus.APPROVED: frozenset(
        {
            PostStatus.AWAITING_APPROVAL,
            PostStatus.APPROVED,
            PostStatus.SCHEDULED,
            PostStatus.PUBLISHING,
            PostStatus.REJECTED,
        }
    ),
    PostStatus.SCHEDULED: frozenset(
        {
            PostStatus.AWAITING_APPROVAL,
            PostStatus.APPROVED,
            PostStatus.SCHEDULED,
            PostStatus.PUBLISHING,
            PostStatus.REJECTED,
        }
    ),
    PostStatus.PUBLISHING: frozenset({PostStatus.PUBLISHED, PostStatus.DELIVERY_UNKNOWN}),
    PostStatus.PUBLISHED: frozenset(),
    PostStatus.DELIVERY_UNKNOWN: frozenset(),
}


def validate_fsm_transition(current: str, target: str) -> None:
    cur = PostStatus(current)
    nxt = PostStatus(target)
    allowed = ALLOWED_FSM_TRANSITIONS.get(cur, frozenset())
    if nxt not in allowed:
        raise ValueError(f"INVALID_FSM_TRANSITION:{cur.value}->{nxt.value}")


class EditorialMode(StrEnum):
    AUTONOMOUS = "autonomous"      # A. Автономная редакция
    VERDICT = "verdict"            # B. Экспертный вердикт (15 сек голос)
    INITIATIVE = "initiative"      # C. Авторская инициатива


class MemoryCategory(StrEnum):
    FACT = "fact"                  # A. Подтверждённые факты
    PREFERENCE = "preference"      # B. Редакционные предпочтения
    FEEDBACK = "feedback"          # D. Накопленная обратная связь
    NOTE = "note"                  # Мысли / воспоминания / заметки автора
    SOURCE = "source"              # Источники и проверенные сведения


class MemoryScope(StrEnum):
    GLOBAL = "global"              # Запомни на будущее / всегда / больше так не делай
    POST_ONLY = "post_only"        # Исправь только этот пост


class UsageStatus(StrEnum):
    RESERVED = "reserved"
    SETTLED = "settled"
    FAILED = "failed"
    UNKNOWN_PENDING_RECONCILE = "unknown_pending_reconcile"
    ABORTED_ON_RESTART = "aborted_on_restart"


class DeliveryMode(StrEnum):
    TEXT_ONLY = "text_only"
    SINGLE_PHOTO_CAPTION = "single_photo_caption"
    SINGLE_VIDEO_CAPTION = "single_video_caption"
    MEDIA_GROUP_CAPTION = "media_group_caption"
    MEDIA_THEN_TEXT = "media_then_text"
    TOO_LONG = "too_long"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def compute_content_sha256(text: str, media_fingerprints: list[dict[str, Any]]) -> str:
    """Deterministic SHA-256 over post text and ordered media fingerprints."""
    payload = {
        "text": text,
        "media": media_fingerprints,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


def classify_delivery_mode(text: str, media_types: list[str]) -> DeliveryMode:
    """Determine Telegram sending strategy per agreed Round 3 table."""
    length = len(text or "")
    if length > TELEGRAM_MESSAGE_LIMIT:
        return DeliveryMode.TOO_LONG
    if not media_types:
        return DeliveryMode.TEXT_ONLY
    if length <= TELEGRAM_CAPTION_LIMIT:
        if len(media_types) == 1:
            if media_types[0] == "video":
                return DeliveryMode.SINGLE_VIDEO_CAPTION
            return DeliveryMode.SINGLE_PHOTO_CAPTION
        return DeliveryMode.MEDIA_GROUP_CAPTION
    return DeliveryMode.MEDIA_THEN_TEXT


@dataclass
class MediaRecord:
    id: int
    post_id: int
    file_path: str
    media_type: str
    source_type: str
    telegram_file_id: str | None
    prompt: str | None
    vision_verdict: str | None
    model_used: str | None
    cost_usd: float
    sha256: str | None
    created_at: str


@dataclass
class PostVersionRecord:
    id: int
    post_id: int
    version_no: int
    text: str
    media_ids: list[int]
    mode: str
    prompt_used: str | None
    content_sha256: str
    created_at: str
    approved_at: str | None = None
    approved_by_tg_id: int | None = None
    approved_scheduled_at: str | None = None
    approved_target_channel: str | None = None


@dataclass
class PostRecord:
    id: int
    topic: str
    mode: str
    status: str
    active_version_id: int | None
    scheduled_at: str | None
    target_channel: str | None
    published_media_ids: list[int] = field(default_factory=list)
    published_media_version_id: int | None = None
    published_media_sha256: str | None = None
    published_text_message_id: int | None = None
    delivery_attempt_id: str | None = None
    delivery_error: str | None = None
    active_op_id: str | None = None
    active_op_kind: str | None = None
    verdict_question: str | None = None
    reactions_json: dict[str, int] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
