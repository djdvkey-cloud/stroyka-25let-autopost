"""Typed runtime configuration loaded strictly from environment variables."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from zoneinfo import ZoneInfo


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class EditorialConfig:
    bot_token: str
    owner_tg_id: int
    channel_id: str
    test_channel_id: str | None
    openai_api_key: str
    # Safety gate (R01): main channel publishing is OFF by default until explicit launch approval.
    allow_main_channel_publish: bool = False
    openai_base_url: str = "https://api.openai.com/v1"
    openai_text_model: str = "gpt-6.1-terra"
    openai_vision_model: str = "gpt-6.1-terra"
    openai_image_model_default: str = "gpt-image-2.6-flare"
    openai_image_model_hq: str = "gpt-image-2.6-sunburst"
    openai_stt_model: str = "gpt-transcribe"
    openai_tts_model: str = "gpt-4o-mini-tts"
    openai_tts_voice: str = "coral"
    default_bot_mode: str = "editorial"
    assistant_max_history: int = 14
    enable_strict_editor: bool = False
    gemini_api_key: str = ""
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    gemini_image_model: str = "gemini-nano-banana-2.1"
    max_output_tokens_text: int = 3200
    max_output_tokens_vision: int = 1600
    max_prompt_chars: int = 24000
    data_dir: Path = Path("/data")
    editorial_profile_path: Path | None = None
    archive_seed_path: Path | None = None
    timezone_name: str = "Asia/Yekaterinburg"
    monthly_budget_usd: float = 15.0
    budget_warn_usd: float = 12.0
    post_budget_limit_usd: float = 1.5
    max_auto_image_attempts: int = 2
    max_auto_text_revisions: int = 2
    late_publish_window_minutes: int = 15
    backup_interval_hours: int = 24
    backup_keep_count: int = 7
    public_channel_slug: str = "stroyka_25let"
    # Schedule: Tuesday (1) and Friday (4) at 19:00 local time.
    publish_weekdays: tuple[int, ...] = (1, 4)
    publish_hour: int = 19
    publish_minute: int = 0
    scheduler_poll_seconds: int = 30

    def __post_init__(self) -> None:
        if (
            self.test_channel_id
            and self.channel_id
            and self.test_channel_id.strip().lower() == self.channel_id.strip().lower()
        ):
            raise ValueError(
                "TEST_CHANNEL_ID must be different from CHANNEL_ID to isolate test deliveries."
            )

    @property
    def db_path(self) -> Path:
        return self.data_dir / "editorial.db"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def profile_path(self) -> Path:
        if self.editorial_profile_path is not None:
            return self.editorial_profile_path
        return self.data_dir / "editorial_profile.json"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.backups_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_env(cls) -> "EditorialConfig":
        data_dir = Path(os.getenv("DATA_DIR", "/data"))
        profile_raw = os.getenv("EDITORIAL_PROFILE_PATH", "").strip()
        seed_raw = os.getenv("ARCHIVE_SEED_PATH", "").strip()
        test_ch = os.getenv("TEST_CHANNEL_ID", "").strip() or None
        return cls(
            bot_token=os.getenv("BOT_TOKEN", "").strip(),
            owner_tg_id=int(os.getenv("OWNER_TG_ID", "0").strip() or "0"),
            channel_id=os.getenv("CHANNEL_ID", "@stroyka_25let").strip(),
            test_channel_id=test_ch,
            openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
            allow_main_channel_publish=_parse_bool(
                os.getenv("ALLOW_MAIN_CHANNEL_PUBLISH"), default=False
            ),
            openai_base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/"),
            openai_text_model=os.getenv("OPENAI_TEXT_MODEL", "gpt-6.1-terra").strip(),
            openai_vision_model=os.getenv("OPENAI_VISION_MODEL", "gpt-6.1-terra").strip(),
            openai_image_model_default=os.getenv(
                "OPENAI_IMAGE_MODEL_DEFAULT", "gpt-image-2.6-flare"
            ).strip(),
            openai_image_model_hq=os.getenv(
                "OPENAI_IMAGE_MODEL_HQ", "gpt-image-2.6-sunburst"
            ).strip(),
            openai_stt_model=os.getenv("OPENAI_STT_MODEL", "gpt-transcribe").strip(),
            openai_tts_model=os.getenv("OPENAI_TTS_MODEL", "gpt-4o-mini-tts").strip(),
            openai_tts_voice=os.getenv("OPENAI_TTS_VOICE", "coral").strip(),
            default_bot_mode=(os.getenv("DEFAULT_BOT_MODE", "editorial").strip().lower() or "editorial"),
            assistant_max_history=int(os.getenv("ASSISTANT_MAX_HISTORY", "14")),
            enable_strict_editor=_parse_bool(os.getenv("ENABLE_STRICT_EDITOR"), default=False),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_base_url=os.getenv(
                "GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"
            ).rstrip("/"),
            gemini_image_model=os.getenv("GEMINI_IMAGE_MODEL", "gemini-nano-banana-2.1").strip(),
            max_output_tokens_text=int(os.getenv("MAX_OUTPUT_TOKENS_TEXT", "3200")),
            max_output_tokens_vision=int(os.getenv("MAX_OUTPUT_TOKENS_VISION", "1600")),
            max_prompt_chars=int(os.getenv("MAX_PROMPT_CHARS", "24000")),
            data_dir=data_dir,
            editorial_profile_path=Path(profile_raw) if profile_raw else None,
            archive_seed_path=Path(seed_raw) if seed_raw else None,
            timezone_name=os.getenv("TIMEZONE", "Asia/Yekaterinburg").strip(),
            monthly_budget_usd=float(os.getenv("MONTHLY_BUDGET_USD", "15.0")),
            budget_warn_usd=float(os.getenv("BUDGET_WARN_USD", "12.0")),
            post_budget_limit_usd=float(os.getenv("POST_BUDGET_LIMIT_USD", "1.5")),
            max_auto_image_attempts=int(os.getenv("MAX_AUTO_IMAGE_ATTEMPTS", "2")),
            max_auto_text_revisions=int(os.getenv("MAX_AUTO_TEXT_REVISIONS", "2")),
            late_publish_window_minutes=int(os.getenv("LATE_PUBLISH_WINDOW_MINUTES", "15")),
            backup_interval_hours=int(os.getenv("BACKUP_INTERVAL_HOURS", "24")),
            backup_keep_count=int(os.getenv("BACKUP_KEEP_COUNT", "7")),
            public_channel_slug=os.getenv("PUBLIC_CHANNEL_SLUG", "stroyka_25let").strip(),
        )
