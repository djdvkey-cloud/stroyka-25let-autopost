"""Editorial memory (4 categories), baseline style profile loader and archive importer."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import re
from typing import Any

from .db import EditorialDB
from .models import MemoryCategory, MemoryScope

logger = logging.getLogger("editorial.memory")

TAG_RE = re.compile(r"#[A-Za-zА-Яа-яЁё0-9_]+")

PERMANENT_MARKERS = (
    "запомни на будущее",
    "запомни:",
    "всегда делай так",
    "всегда ",
    "больше так не делай",
    "никогда не ",
    "на будущее",
)

# Non-sensitive default rules; concrete personal facts live only in /data/editorial_profile.json.
BASELINE_AUTHOR_RULES: list[str] = [
    "Спокойный, честный голос инженера-практика; без кликбейта, кричащих эмодзи и инфоцыганских списков.",
    "Короткие абзацы по 1–3 предложения, сильная первая фраза, практический вывод и уместный вопрос в финале.",
    "При рассказах о строительстве собственного дома использовать местоимение «мы».",
    "Не придумывать обстоятельства реальных событий, фиктивные воспоминания и позицию автора.",
    "Не превращать канал в рекламную площадку сторонних сервисов.",
    "Не выдавать сгенерированные изображения-реконструкции за подлинные архивные фотографии.",
]


def extract_tags(text: str) -> list[str]:
    seen: list[str] = []
    for tag in TAG_RE.findall(text or ""):
        if tag not in seen:
            seen.append(tag)
    return seen


def classify_feedback_scope(instruction: str) -> MemoryScope:
    """Distinguish one-off post edit from a permanent editorial rule."""
    low = (instruction or "").strip().lower()
    for marker in PERMANENT_MARKERS:
        if marker in low:
            return MemoryScope.GLOBAL
    return MemoryScope.POST_ONLY


class EditorialMemory:
    """Manages baseline profile (separate from learned preferences), memory_items and archive."""

    def __init__(self, db: EditorialDB, profile_path: Path):
        self.db = db
        self.profile_path = Path(profile_path)
        self.profile_loaded_from_file: bool = False
        self._baseline_profile: dict[str, Any] = self._load_baseline_profile()

    def _load_baseline_profile(self) -> dict[str, Any]:
        if self.profile_path.is_file():
            try:
                data = json.loads(self.profile_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self.profile_loaded_from_file = True
                    return data
            except (OSError, ValueError) as exc:
                logger.warning("Failed to parse editorial profile %s: %s", self.profile_path, exc)
        self.profile_loaded_from_file = False
        logger.warning(
            "Editorial profile file not found at %s — using generic fallback rules.",
            self.profile_path,
        )
        return {
            "channel_name": "25 лет стройки",
            "baseline_rules": list(BASELINE_AUTHOR_RULES),
            "target_length_chars": {"min": 1100, "max": 1950},
            "rubrics": ["#Путь", "#МойДом", "#Разбор", "#25летСтройки"],
        }

    def reload_baseline_profile(self) -> dict[str, Any]:
        self._baseline_profile = self._load_baseline_profile()
        return self._baseline_profile

    @property
    def baseline_profile(self) -> dict[str, Any]:
        return self._baseline_profile

    def import_archive_snapshot(self, snapshot_path: Path, channel_id: str = "") -> int:
        """Import posts from local posts_snapshot.json into published_archive (idempotent)."""
        path = Path(snapshot_path)
        if not path.is_file():
            return 0
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return 0
        imported = 0
        for item in raw:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            pid = item.get("id")
            if not text or len(text) < 80 or pid is None:
                continue
            if text.startswith('"25 лет стройки" pinned') or text == "Channel created":
                continue
            views_raw = str(item.get("views") or "").strip()
            views = int(views_raw) if views_raw.isdigit() else None
            tags = extract_tags(text)
            self.db.upsert_archive_post(
                channel_post_id=int(pid),
                published_at=str(item.get("date") or ""),
                text=text,
                tags=tags,
                views=views,
                source="import",
                channel_id=channel_id,
            )
            imported += 1
        return imported

    def record_author_instruction(
        self, instruction: str, post_id: int | None = None
    ) -> tuple[MemoryScope, int]:
        scope = classify_feedback_scope(instruction)
        category = (
            MemoryCategory.PREFERENCE if scope == MemoryScope.GLOBAL else MemoryCategory.FEEDBACK
        )
        mid = self.db.add_memory_item(
            category=str(category),
            scope=str(scope),
            content=instruction,
            post_id=post_id if scope == MemoryScope.POST_ONLY else None,
        )
        return scope, mid

    def add_confirmed_fact(self, fact: str) -> int:
        return self.db.add_memory_item(
            category=str(MemoryCategory.FACT),
            scope=str(MemoryScope.GLOBAL),
            content=fact,
        )

    def add_author_note(self, note: str, post_id: int | None = None) -> int:
        return self.db.add_memory_item(
            category=str(MemoryCategory.NOTE),
            scope=str(MemoryScope.POST_ONLY if post_id else MemoryScope.GLOBAL),
            content=note,
            post_id=post_id,
        )

    def add_source(self, source_note: str, post_id: int | None = None) -> int:
        return self.db.add_memory_item(
            category=str(MemoryCategory.SOURCE),
            scope=str(MemoryScope.POST_ONLY if post_id else MemoryScope.GLOBAL),
            content=source_note,
            post_id=post_id,
        )

    def build_prompt_context(self, post_id: int | None = None, max_archive: int = 20) -> str:
        """Assemble structured system context keeping baseline profile distinct from learned rules."""
        sections: list[str] = []

        sections.append("## Базовый редакционный профиль")
        rules = self._baseline_profile.get("baseline_rules") or BASELINE_AUTHOR_RULES
        for r in rules:
            sections.append(f"- {r}")
        style_notes = self._baseline_profile.get("style_summary")
        if style_notes:
            sections.append(f"Стиль: {style_notes}")
        open_threads = self._baseline_profile.get("unfinished_threads") or []
        if open_threads:
            sections.append("Незавершённые сюжетные линии: " + "; ".join(open_threads))

        style_examples = self._baseline_profile.get("style_examples") or []
        if style_examples:
            sections.append(
                "\n## Эталонные посты автора (ориентируйся на живой голос, ритм, глубину и лаконичность, "
                "но НЕ копируй и НЕ повторяй их сюжеты; избегай учебных клише вроде «Практический вывод простой:» "
                "и не вставляй обязательный вопрос читателям в каждый пост)"
            )
            for idx, ex in enumerate(style_examples[:3], start=1):
                if isinstance(ex, dict):
                    label = ex.get("label") or f"Образец {idx}"
                    body = str(ex.get("text") or "").strip()
                else:
                    label = f"Образец {idx}"
                    body = str(ex).strip()
                if body:
                    sections.append(f"### {label}\n{body}")

        facts = self.db.get_memory_items(
            scope=str(MemoryScope.GLOBAL), category=str(MemoryCategory.FACT)
        )
        if facts:
            sections.append("\n## Подтверждённые факты автора")
            for f in facts:
                sections.append(f"- {f['content']}")

        prefs = self.db.get_memory_items(
            scope=str(MemoryScope.GLOBAL), category=str(MemoryCategory.PREFERENCE)
        )
        if prefs:
            sections.append("\n## Накопленные редакционные предпочтения автора")
            for p in prefs:
                sections.append(f"- {p['content']}")

        if post_id is not None:
            local_items = self.db.get_memory_items(scope=str(MemoryScope.POST_ONLY), post_id=post_id)
            if local_items:
                sections.append("\n## Замечания, источники и заметки только для этого поста")
                for it in local_items:
                    sections.append(f"- [{it['category']}] {it['content']}")

        archive = self.db.list_archive(limit=max_archive)
        if archive:
            sections.append("\n## Архив уже вышедших публикаций (не повторять темы)")
            for a in archive:
                first_line = a["text"].splitlines()[0][:110]
                tags = " ".join(a.get("tags") or [])
                sections.append(
                    f"- #{a['channel_post_id']} ({a['published_at'][:10]}): {first_line} {tags}".strip()
                )

        return "\n".join(sections)
