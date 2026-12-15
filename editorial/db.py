"""SQLite persistence layer (7 tables, DELETE mode, safe v1->v3 migration, versioned partial delivery)."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator
import uuid

from .models import (
    MediaRecord,
    PROTECTED_STATUSES,
    PostRecord,
    PostStatus,
    PostVersionRecord,
    UsageStatus,
    compute_content_sha256,
    utc_now_iso,
    validate_fsm_transition,
)

SCHEMA_VERSION = 3

API_USAGE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS api_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id TEXT NOT NULL UNIQUE,
    post_id INTEGER REFERENCES posts(id) ON DELETE SET NULL,
    kind TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN (
        'reserved', 'settled', 'failed', 'unknown_pending_reconcile', 'aborted_on_restart'
    )),
    estimated_usd REAL NOT NULL DEFAULT 0.0,
    actual_usd REAL,
    is_estimated INTEGER NOT NULL DEFAULT 1,
    input_tokens INTEGER,
    output_tokens INTEGER,
    error_text TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

SCHEMA_SQL = (
    """
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    active_version_id INTEGER,
    scheduled_at TEXT,
    target_channel TEXT,
    published_media_ids_json TEXT NOT NULL DEFAULT '[]',
    published_media_version_id INTEGER,
    published_media_sha256 TEXT,
    published_text_message_id INTEGER,
    delivery_attempt_id TEXT,
    delivery_error TEXT,
    active_op_id TEXT,
    active_op_kind TEXT,
    verdict_question TEXT,
    reactions_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS post_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL,
    text TEXT NOT NULL,
    media_ids_json TEXT NOT NULL DEFAULT '[]',
    mode TEXT NOT NULL,
    prompt_used TEXT,
    content_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    approved_at TEXT,
    approved_by_tg_id INTEGER,
    approved_scheduled_at TEXT,
    approved_target_channel TEXT,
    UNIQUE(post_id, version_no)
);

CREATE TABLE IF NOT EXISTS media (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    file_path TEXT NOT NULL,
    media_type TEXT NOT NULL CHECK(media_type IN ('photo', 'video')),
    source_type TEXT NOT NULL CHECK(source_type IN ('openai', 'user_photo', 'user_video', 'gemini')),
    telegram_file_id TEXT,
    prompt TEXT,
    vision_verdict TEXT,
    model_used TEXT,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    sha256 TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL CHECK(category IN ('fact', 'preference', 'feedback', 'note', 'source')),
    scope TEXT NOT NULL CHECK(scope IN ('global', 'post_only')),
    post_id INTEGER REFERENCES posts(id) ON DELETE SET NULL,
    content TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS published_archive (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL DEFAULT '',
    channel_post_id INTEGER UNIQUE,
    published_at TEXT NOT NULL,
    text TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    views INTEGER,
    reactions_json TEXT NOT NULL DEFAULT '{}',
    source TEXT NOT NULL DEFAULT 'import' CHECK(source IN ('import', 'bot')),
    created_at TEXT NOT NULL
);
"""
    + API_USAGE_TABLE_SQL
    + """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_posts_status_sched ON posts(status, scheduled_at);
CREATE INDEX IF NOT EXISTS idx_versions_post ON post_versions(post_id, version_no);
CREATE INDEX IF NOT EXISTS idx_memory_active ON memory_items(active, scope, category);
CREATE INDEX IF NOT EXISTS idx_usage_created ON api_usage(created_at, status);
"""
)


def file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_media_list_sha256(fingerprints: list[dict[str, Any]]) -> str:
    raw = json.dumps(fingerprints, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


class EditorialDB:
    """Single-instance SQLite store tuned for Amvera persistent volume (/data)."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _open_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = self._open_conn()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        """Create/migrate schema atomically; recreate api_usage if CHECK constraint is legacy (R18)."""
        conn = self._open_conn()
        try:
            # Disable FK enforcement strictly during potential table rebuild, re-enable & verify after.
            conn.execute("PRAGMA foreign_keys=OFF;")
            conn.execute("BEGIN IMMEDIATE;")

            # Ensure all 7 base tables exist (safe on both fresh DB and partial legacy v1 DB).
            for stmt in [s.strip() for s in SCHEMA_SQL.split(";") if s.strip()]:
                conn.execute(stmt + ";")

            # Migrate published_archive columns (v1 -> v2+)
            arch_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(published_archive);").fetchall()
            }
            if "channel_id" not in arch_cols:
                conn.execute(
                    "ALTER TABLE published_archive ADD COLUMN channel_id TEXT NOT NULL DEFAULT '';"
                )

            # Migrate posts columns (v2 -> v3: versioned partial delivery + delivery_attempt_id)
            post_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(posts);").fetchall()
            }
            if "published_media_version_id" not in post_cols:
                conn.execute("ALTER TABLE posts ADD COLUMN published_media_version_id INTEGER;")
            if "published_media_sha256" not in post_cols:
                conn.execute("ALTER TABLE posts ADD COLUMN published_media_sha256 TEXT;")
            if "delivery_attempt_id" not in post_cols:
                conn.execute("ALTER TABLE posts ADD COLUMN delivery_attempt_id TEXT;")

            # R18: Inspect actual CREATE TABLE SQL of api_usage; rebuild if legacy CHECK lacks
            # 'unknown_pending_reconcile' or column 'is_estimated' is missing.
            tbl_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='api_usage'"
            ).fetchone()
            tbl_sql = str(tbl_row["sql"] or "") if tbl_row else ""
            usage_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(api_usage);").fetchall()
            }
            if "unknown_pending_reconcile" not in tbl_sql or "is_estimated" not in usage_cols:
                conn.execute(
                    """
                    CREATE TABLE api_usage_migrated (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        operation_id TEXT NOT NULL UNIQUE,
                        post_id INTEGER REFERENCES posts(id) ON DELETE SET NULL,
                        kind TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        model TEXT NOT NULL,
                        status TEXT NOT NULL CHECK(status IN (
                            'reserved', 'settled', 'failed', 'unknown_pending_reconcile', 'aborted_on_restart'
                        )),
                        estimated_usd REAL NOT NULL DEFAULT 0.0,
                        actual_usd REAL,
                        is_estimated INTEGER NOT NULL DEFAULT 1,
                        input_tokens INTEGER,
                        output_tokens INTEGER,
                        error_text TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                is_est_expr = "COALESCE(is_estimated, 1)" if "is_estimated" in usage_cols else "1"
                conn.execute(
                    f"""
                    INSERT INTO api_usage_migrated(
                        id, operation_id, post_id, kind, provider, model, status,
                        estimated_usd, actual_usd, is_estimated, input_tokens, output_tokens,
                        error_text, created_at, updated_at
                    )
                    SELECT
                        id, operation_id, post_id, kind, provider, model, status,
                        estimated_usd, actual_usd, {is_est_expr}, input_tokens, output_tokens,
                        error_text, created_at, updated_at
                    FROM api_usage;
                    """
                )
                conn.execute("DROP TABLE api_usage;")
                conn.execute("ALTER TABLE api_usage_migrated RENAME TO api_usage;")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_usage_created ON api_usage(created_at, status);"
                )

            # Verify integrity & foreign keys BEFORE bumping PRAGMA user_version (R18)
            integrity = conn.execute("PRAGMA integrity_check;").fetchall()
            if not integrity or str(integrity[0][0]).lower() != "ok":
                raise RuntimeError(f"SQLite integrity_check failed during migration: {integrity}")
            fk_issues = conn.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_issues:
                raise RuntimeError(f"SQLite foreign_key_check failed during migration: {fk_issues}")

            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO settings(key, value, updated_at)
                VALUES ('schema_version', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (str(SCHEMA_VERSION), now),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            try:
                conn.execute("PRAGMA foreign_keys=ON;")
            except sqlite3.Error:
                pass
            conn.close()

    def get_schema_version(self) -> int:
        with self.connect() as conn:
            row = conn.execute("PRAGMA user_version;").fetchone()
            return int(row[0])

    def get_journal_mode(self) -> str:
        with self.connect() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).upper()

    def list_tables(self) -> list[str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            return [str(r["name"]) for r in rows]

    def backup_to(self, dest_path: Path) -> Path:
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        src = self._open_conn()
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        return dest

    # ---- Settings ----

    def set_setting(self, key: str, value: str) -> None:
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, value, now),
            )

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    # ---- Row Mappers ----

    @staticmethod
    def _row_to_post(row: sqlite3.Row) -> PostRecord:
        return PostRecord(
            id=int(row["id"]),
            topic=str(row["topic"]),
            mode=str(row["mode"]),
            status=str(row["status"]),
            active_version_id=int(row["active_version_id"]) if row["active_version_id"] is not None else None,
            scheduled_at=row["scheduled_at"],
            target_channel=row["target_channel"],
            published_media_ids=json.loads(row["published_media_ids_json"] or "[]"),
            published_media_version_id=(
                int(row["published_media_version_id"])
                if row["published_media_version_id"] is not None
                else None
            ),
            published_media_sha256=row["published_media_sha256"],
            published_text_message_id=(
                int(row["published_text_message_id"])
                if row["published_text_message_id"] is not None
                else None
            ),
            delivery_attempt_id=row["delivery_attempt_id"],
            delivery_error=row["delivery_error"],
            active_op_id=row["active_op_id"],
            active_op_kind=row["active_op_kind"],
            verdict_question=row["verdict_question"],
            reactions_json=json.loads(row["reactions_json"] or "{}"),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_version(row: sqlite3.Row) -> PostVersionRecord:
        return PostVersionRecord(
            id=int(row["id"]),
            post_id=int(row["post_id"]),
            version_no=int(row["version_no"]),
            text=str(row["text"]),
            media_ids=json.loads(row["media_ids_json"] or "[]"),
            mode=str(row["mode"]),
            prompt_used=row["prompt_used"],
            content_sha256=str(row["content_sha256"]),
            created_at=str(row["created_at"]),
            approved_at=row["approved_at"],
            approved_by_tg_id=int(row["approved_by_tg_id"]) if row["approved_by_tg_id"] is not None else None,
            approved_scheduled_at=row["approved_scheduled_at"],
            approved_target_channel=row["approved_target_channel"],
        )

    @staticmethod
    def _row_to_media(row: sqlite3.Row) -> MediaRecord:
        return MediaRecord(
            id=int(row["id"]),
            post_id=int(row["post_id"]),
            file_path=str(row["file_path"]),
            media_type=str(row["media_type"]),
            source_type=str(row["source_type"]),
            telegram_file_id=row["telegram_file_id"],
            prompt=row["prompt"],
            vision_verdict=row["vision_verdict"],
            model_used=row["model_used"],
            cost_usd=float(row["cost_usd"] or 0.0),
            sha256=row["sha256"],
            created_at=str(row["created_at"]),
        )

    # ---- Posts & Immutable Versions ----

    def create_post(
        self,
        topic: str,
        mode: str,
        status: str = PostStatus.IDEA,
        target_channel: str | None = None,
        verdict_question: str | None = None,
    ) -> PostRecord:
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO posts(topic, mode, status, target_channel, verdict_question, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (topic, mode, str(status), target_channel, verdict_question, now, now),
            )
            post_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            return self._row_to_post(row)

    def get_post(self, post_id: int) -> PostRecord | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            return self._row_to_post(row) if row else None

    def update_post_topic(self, post_id: int, topic: str) -> None:
        cleaned = (topic or "").strip()[:120]
        if not cleaned:
            return
        with self.transaction() as conn:
            conn.execute(
                "UPDATE posts SET topic = ?, updated_at = ? WHERE id = ?",
                (cleaned, utc_now_iso(), post_id),
            )

    def list_posts(self, statuses: list[str] | None = None, limit: int = 20) -> list[PostRecord]:
        with self.connect() as conn:
            if statuses:
                placeholders = ",".join("?" for _ in statuses)
                rows = conn.execute(
                    f"SELECT * FROM posts WHERE status IN ({placeholders}) ORDER BY id DESC LIMIT ?",
                    (*statuses, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM posts ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_post(r) for r in rows]

    def add_media(
        self,
        post_id: int,
        file_path: str,
        media_type: str,
        source_type: str,
        telegram_file_id: str | None = None,
        prompt: str | None = None,
        vision_verdict: str | None = None,
        model_used: str | None = None,
        cost_usd: float = 0.0,
        sha256: str | None = None,
    ) -> MediaRecord:
        now = utc_now_iso()
        digest = sha256 or file_sha256(Path(file_path))
        with self.transaction() as conn:
            prow = conn.execute("SELECT status FROM posts WHERE id = ?", (post_id,)).fetchone()
            if not prow:
                raise ValueError(f"Post {post_id} not found")
            if PostStatus(str(prow["status"])) in PROTECTED_STATUSES:
                raise ValueError(f"PROTECTED_STATE:{prow['status']}")
            cur = conn.execute(
                """
                INSERT INTO media(
                    post_id, file_path, media_type, source_type, telegram_file_id,
                    prompt, vision_verdict, model_used, cost_usd, sha256, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    post_id,
                    file_path,
                    media_type,
                    source_type,
                    telegram_file_id,
                    prompt,
                    vision_verdict,
                    model_used,
                    cost_usd,
                    digest,
                    now,
                ),
            )
            mid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM media WHERE id = ?", (mid,)).fetchone()
            return self._row_to_media(row)

    def get_media_ordered(self, media_ids: list[int]) -> list[MediaRecord]:
        if not media_ids:
            return []
        with self.connect() as conn:
            placeholders = ",".join("?" for _ in media_ids)
            rows = conn.execute(
                f"SELECT * FROM media WHERE id IN ({placeholders})",
                tuple(media_ids),
            ).fetchall()
            by_id = {int(r["id"]): self._row_to_media(r) for r in rows}
            return [by_id[mid] for mid in media_ids if mid in by_id]

    def _build_media_fingerprints(
        self,
        conn: sqlite3.Connection,
        media_ids: list[int],
        *,
        verify_live_disk_bytes: bool = False,
    ) -> list[dict[str, Any]]:
        if not media_ids:
            return []
        placeholders = ",".join("?" for _ in media_ids)
        rows = conn.execute(
            f"SELECT id, media_type, file_path, telegram_file_id, sha256 FROM media WHERE id IN ({placeholders})",
            tuple(media_ids),
        ).fetchall()
        by_id = {int(r["id"]): r for r in rows}
        fingerprints: list[dict[str, Any]] = []
        for idx, mid in enumerate(media_ids):
            r = by_id.get(mid)
            if r is None:
                raise ValueError(f"MEDIA_NOT_FOUND:{mid}")
            recorded_sha = r["sha256"]
            fpath = Path(str(r["file_path"]))
            if verify_live_disk_bytes:
                if fpath.is_file():
                    live_sha = file_sha256(fpath)
                    if recorded_sha and live_sha != recorded_sha:
                        raise ValueError(f"MEDIA_FILE_MODIFIED:id={mid}")
                    effective_sha = live_sha
                elif r["telegram_file_id"] and not recorded_sha:
                    effective_sha = recorded_sha
                else:
                    raise ValueError(f"MEDIA_FILE_MISSING:id={mid}")
            else:
                effective_sha = recorded_sha
            fingerprints.append(
                {
                    "order": idx,
                    "id": mid,
                    "media_type": r["media_type"],
                    "file_path": r["file_path"],
                    "telegram_file_id": r["telegram_file_id"],
                    "sha256": effective_sha,
                }
            )
        return fingerprints

    def verify_version_integrity(self, post_id: int, version_id: int) -> str:
        """Re-read actual disk bytes of local media, check content_sha256, return media_list_sha256."""
        with self.connect() as conn:
            vrow = conn.execute(
                "SELECT * FROM post_versions WHERE id = ? AND post_id = ?",
                (version_id, post_id),
            ).fetchone()
            if not vrow:
                raise ValueError("VERSION_NOT_FOUND")
            media_ids = json.loads(vrow["media_ids_json"] or "[]")
            live_fps = self._build_media_fingerprints(
                conn, media_ids, verify_live_disk_bytes=True
            )
            recomputed = compute_content_sha256(str(vrow["text"]), live_fps)
            if recomputed != str(vrow["content_sha256"]):
                raise ValueError("CONTENT_HASH_MISMATCH")
            return compute_media_list_sha256(live_fps)

    def create_version(
        self,
        post_id: int,
        text: str,
        media_ids: list[int],
        mode: str,
        prompt_used: str | None = None,
        new_status: str = PostStatus.AWAITING_APPROVAL,
        expected_base_version_id: int | None = None,
    ) -> PostVersionRecord:
        """Create immutable version inside transaction; enforces FSM & base-version check (R02, R05)."""
        now = utc_now_iso()
        with self.transaction() as conn:
            prow = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            if not prow:
                raise ValueError(f"Post {post_id} not found")
            current_status = str(prow["status"])
            if PostStatus(current_status) in PROTECTED_STATUSES:
                raise ValueError(f"PROTECTED_STATE:{current_status}")
            validate_fsm_transition(current_status, str(new_status))

            if (
                expected_base_version_id is not None
                and prow["active_version_id"] != expected_base_version_id
            ):
                raise ValueError("BASE_VERSION_CHANGED")

            row = conn.execute(
                "SELECT COALESCE(MAX(version_no), 0) AS max_v FROM post_versions WHERE post_id = ?",
                (post_id,),
            ).fetchone()
            next_v = int(row["max_v"]) + 1
            fingerprints = self._build_media_fingerprints(
                conn, media_ids, verify_live_disk_bytes=True
            )
            digest = compute_content_sha256(text, fingerprints)
            cur = conn.execute(
                """
                INSERT INTO post_versions(
                    post_id, version_no, text, media_ids_json, mode, prompt_used,
                    content_sha256, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    post_id,
                    next_v,
                    text,
                    json.dumps(media_ids),
                    mode,
                    prompt_used,
                    digest,
                    now,
                ),
            )
            vid = int(cur.lastrowid)
            conn.execute(
                """
                UPDATE posts
                SET active_version_id = ?,
                    status = ?,
                    scheduled_at = NULL,
                    delivery_error = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (vid, str(new_status), now, post_id),
            )
            vrow = conn.execute("SELECT * FROM post_versions WHERE id = ?", (vid,)).fetchone()
            return self._row_to_version(vrow)

    def get_version(self, version_id: int) -> PostVersionRecord | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM post_versions WHERE id = ?", (version_id,)).fetchone()
            return self._row_to_version(row) if row else None

    def get_active_version(self, post_id: int) -> PostVersionRecord | None:
        post = self.get_post(post_id)
        if not post or post.active_version_id is None:
            return None
        return self.get_version(post.active_version_id)

    def approve_version(
        self,
        post_id: int,
        version_id: int,
        owner_tg_id: int,
        scheduled_at: str | None,
        target_channel: str,
        *,
        allow_reschedule: bool = False,
    ) -> tuple[PostRecord, PostVersionRecord]:
        """Bind approval strictly to active version_id, live media SHA-256, owner & schedule."""
        now = utc_now_iso()
        with self.transaction() as conn:
            prow = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            if not prow:
                raise ValueError(f"Post {post_id} not found")
            if prow["active_version_id"] != version_id:
                raise ValueError("STALE_VERSION")
            if prow["active_op_id"] is not None:
                raise ValueError("OPERATION_IN_PROGRESS")

            cur_status = str(prow["status"])
            if PostStatus(cur_status) in PROTECTED_STATUSES:
                raise ValueError(f"PROTECTED_STATE:{cur_status}")

            vrow = conn.execute(
                "SELECT * FROM post_versions WHERE id = ? AND post_id = ?",
                (version_id, post_id),
            ).fetchone()
            if not vrow:
                raise ValueError("VERSION_NOT_FOUND")

            media_ids = json.loads(vrow["media_ids_json"] or "[]")
            recomputed = compute_content_sha256(
                str(vrow["text"]),
                self._build_media_fingerprints(conn, media_ids, verify_live_disk_bytes=True),
            )
            if recomputed != str(vrow["content_sha256"]):
                raise ValueError("CONTENT_HASH_MISMATCH")

            effective_schedule = scheduled_at
            if (
                not allow_reschedule
                and scheduled_at is not None
                and vrow["approved_at"] is not None
                and cur_status == PostStatus.SCHEDULED
                and prow["scheduled_at"] is not None
                and prow["target_channel"] == target_channel
            ):
                effective_schedule = str(prow["scheduled_at"])

            next_status = PostStatus.SCHEDULED if effective_schedule else PostStatus.APPROVED
            validate_fsm_transition(cur_status, str(next_status))

            conn.execute(
                """
                UPDATE post_versions
                SET approved_at = COALESCE(approved_at, ?),
                    approved_by_tg_id = ?,
                    approved_scheduled_at = ?,
                    approved_target_channel = ?
                WHERE id = ?
                """,
                (now, owner_tg_id, effective_schedule, target_channel, version_id),
            )
            conn.execute(
                """
                UPDATE posts
                SET status = ?,
                    scheduled_at = ?,
                    target_channel = ?,
                    delivery_error = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (str(next_status), effective_schedule, target_channel, now, post_id),
            )
            new_p = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            new_v = conn.execute("SELECT * FROM post_versions WHERE id = ?", (version_id,)).fetchone()
            return self._row_to_post(new_p), self._row_to_version(new_v)

    def update_post_status(
        self,
        post_id: int,
        status: str,
        delivery_error: str | None = None,
        clear_schedule: bool = False,
    ) -> PostRecord:
        now = utc_now_iso()
        with self.transaction() as conn:
            prow = conn.execute("SELECT status FROM posts WHERE id = ?", (post_id,)).fetchone()
            if not prow:
                raise ValueError(f"Post {post_id} not found")
            validate_fsm_transition(str(prow["status"]), str(status))
            if clear_schedule:
                conn.execute(
                    """
                    UPDATE posts
                    SET status = ?, delivery_error = ?, scheduled_at = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (str(status), delivery_error, now, post_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE posts
                    SET status = ?, delivery_error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (str(status), delivery_error, now, post_id),
                )
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            return self._row_to_post(row)

    def resolve_delivery_unknown(
        self,
        post_id: int,
        *,
        delivered: bool,
        note: str | None = None,
        media_message_ids: list[int] | None = None,
        text_message_id: int | None = None,
        tags: list[str] | None = None,
        expected_attempt_id: str | None = None,
        require_attempt_match: bool = False,
        clear_partial_media: bool = False,
    ) -> PostRecord:
        """Manual reconciliation out of DELIVERY_UNKNOWN; syncs archive on delivered=True (R15, R16, R21)."""
        now = utc_now_iso()
        with self.transaction() as conn:
            prow = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            if not prow:
                raise ValueError(f"Post {post_id} not found")
            if prow["status"] != PostStatus.DELIVERY_UNKNOWN:
                raise ValueError(f"NOT_DELIVERY_UNKNOWN:{prow['status']}")
            actual_attempt = str(prow["delivery_attempt_id"] or "")
            if require_attempt_match and actual_attempt:
                if not expected_attempt_id or expected_attempt_id != actual_attempt:
                    raise ValueError("STALE_DELIVERY_ATTEMPT")
            elif (
                expected_attempt_id is not None
                and actual_attempt
                and expected_attempt_id != actual_attempt
            ):
                raise ValueError("STALE_DELIVERY_ATTEMPT")

            if delivered:
                m_ids = (
                    media_message_ids
                    if media_message_ids is not None
                    else json.loads(prow["published_media_ids_json"] or "[]")
                )
                t_id = (
                    text_message_id
                    if text_message_id is not None
                    else prow["published_text_message_id"]
                )
                conn.execute(
                    """
                    UPDATE posts
                    SET status = ?,
                        published_media_ids_json = ?,
                        published_text_message_id = ?,
                        delivery_error = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        str(PostStatus.PUBLISHED),
                        json.dumps(m_ids),
                        t_id,
                        note or "Подтверждено вручную владельцем.",
                        now,
                        post_id,
                    ),
                )
                # R16: Synchronize published_archive inside the SAME transaction (no duplicates).
                vrow = (
                    conn.execute(
                        "SELECT text FROM post_versions WHERE id = ?", (prow["active_version_id"],)
                    ).fetchone()
                    if prow["active_version_id"] is not None
                    else None
                )
                if vrow is not None:
                    archive_post_id = t_id or (m_ids[0] if m_ids else -post_id)
                    channel_id = str(prow["target_channel"] or "")
                    conn.execute(
                        """
                        INSERT INTO published_archive(
                            channel_id, channel_post_id, published_at, text, tags_json, source, created_at
                        )
                        VALUES (?, ?, ?, ?, ?, 'bot', ?)
                        ON CONFLICT(channel_post_id) DO NOTHING
                        """,
                        (
                            channel_id,
                            int(archive_post_id),
                            now,
                            str(vrow["text"]),
                            json.dumps(tags or [], ensure_ascii=False),
                            now,
                        ),
                    )
            else:
                if prow["active_version_id"] is not None:
                    conn.execute(
                        """
                        UPDATE post_versions
                        SET approved_at = NULL, approved_by_tg_id = NULL,
                            approved_scheduled_at = NULL, approved_target_channel = NULL
                        WHERE id = ?
                        """,
                        (prow["active_version_id"],),
                    )
                if clear_partial_media:
                    conn.execute(
                        """
                        UPDATE posts
                        SET status = ?,
                            scheduled_at = NULL,
                            published_media_ids_json = '[]',
                            published_media_version_id = NULL,
                            published_media_sha256 = NULL,
                            delivery_error = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            str(PostStatus.AWAITING_APPROVAL),
                            note or "Частичная доставка сброшена вручную; требуется новое утверждение.",
                            now,
                            post_id,
                        ),
                    )
                else:
                    # R15: Keep partial media record bound to its version & sha256!
                    conn.execute(
                        """
                        UPDATE posts
                        SET status = ?,
                            scheduled_at = NULL,
                            delivery_error = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            str(PostStatus.AWAITING_APPROVAL),
                            note or "Владелец подтвердил, что пост не вышел; требуется новое утверждение.",
                            now,
                            post_id,
                        ),
                    )
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            return self._row_to_post(row)

    def try_claim_publishing(
        self, post_id: int, version_id: int, expected_target_channel: str
    ) -> str | None:
        """Atomically claim APPROVED/SCHEDULED -> PUBLISHING; returns unique delivery_attempt_id."""
        now = utc_now_iso()
        attempt_id = uuid.uuid4().hex[:8]
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE posts
                SET status = ?,
                    delivery_attempt_id = ?,
                    delivery_error = NULL,
                    updated_at = ?
                WHERE id = ?
                  AND active_version_id = ?
                  AND active_op_id IS NULL
                  AND target_channel = ?
                  AND status IN (?, ?)
                  AND EXISTS (
                      SELECT 1 FROM post_versions
                      WHERE id = ?
                        AND post_id = ?
                        AND approved_at IS NOT NULL
                        AND approved_by_tg_id IS NOT NULL
                        AND approved_target_channel = ?
                        AND COALESCE(approved_scheduled_at, '') = COALESCE(posts.scheduled_at, '')
                  )
                """,
                (
                    str(PostStatus.PUBLISHING),
                    attempt_id,
                    now,
                    post_id,
                    version_id,
                    expected_target_channel,
                    str(PostStatus.APPROVED),
                    str(PostStatus.SCHEDULED),
                    version_id,
                    post_id,
                    expected_target_channel,
                ),
            )
            return attempt_id if cur.rowcount == 1 else None

    def record_media_sent(
        self,
        post_id: int,
        message_ids: list[int],
        *,
        version_id: int,
        media_sha256: str,
    ) -> None:
        """Persist partial media delivery bound strictly to version_id and media_sha256 (R15)."""
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE posts
                SET published_media_ids_json = ?,
                    published_media_version_id = ?,
                    published_media_sha256 = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (json.dumps(message_ids), version_id, media_sha256, now, post_id),
            )

    def mark_published(
        self,
        post_id: int,
        channel_id: str,
        media_message_ids: list[int],
        text_message_id: int | None,
        published_text: str,
        tags: list[str],
    ) -> PostRecord:
        now = utc_now_iso()
        primary_msg_id = text_message_id or (media_message_ids[0] if media_message_ids else None)
        with self.transaction() as conn:
            prow = conn.execute("SELECT status FROM posts WHERE id = ?", (post_id,)).fetchone()
            if not prow:
                raise ValueError(f"Post {post_id} not found")
            validate_fsm_transition(str(prow["status"]), str(PostStatus.PUBLISHED))
            conn.execute(
                """
                UPDATE posts
                SET status = ?,
                    published_media_ids_json = ?,
                    published_text_message_id = ?,
                    delivery_error = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    str(PostStatus.PUBLISHED),
                    json.dumps(media_message_ids),
                    text_message_id,
                    now,
                    post_id,
                ),
            )
            if primary_msg_id is not None:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO published_archive(
                        channel_id, channel_post_id, published_at, text, tags_json, source, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, 'bot', ?)
                    """,
                    (
                        channel_id,
                        primary_msg_id,
                        now,
                        published_text,
                        json.dumps(tags, ensure_ascii=False),
                        now,
                    ),
                )
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            return self._row_to_post(row)

    # ---- Persistent Background Operation Locks (R05, R14) ----

    def start_operation(
        self, post_id: int, op_id: str, op_kind: str, *, suspend_approval: bool = False
    ) -> bool:
        """Atomically lock post for background op; optionally suspend existing approval immediately."""
        now = utc_now_iso()
        with self.transaction() as conn:
            prow = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            if not prow:
                raise ValueError(f"Post {post_id} not found")
            if PostStatus(str(prow["status"])) in PROTECTED_STATUSES:
                raise ValueError(f"PROTECTED_STATE:{prow['status']}")
            if prow["active_op_id"] is not None:
                return False

            if suspend_approval and prow["status"] in (PostStatus.APPROVED, PostStatus.SCHEDULED):
                conn.execute(
                    """
                    UPDATE posts
                    SET active_op_id = ?,
                        active_op_kind = ?,
                        status = ?,
                        scheduled_at = NULL,
                        updated_at = ?
                    WHERE id = ? AND active_op_id IS NULL
                    """,
                    (op_id, op_kind, str(PostStatus.AWAITING_APPROVAL), now, post_id),
                )
                if prow["active_version_id"] is not None:
                    conn.execute(
                        """
                        UPDATE post_versions
                        SET approved_at = NULL, approved_by_tg_id = NULL,
                            approved_scheduled_at = NULL, approved_target_channel = NULL
                        WHERE id = ?
                        """,
                        (prow["active_version_id"],),
                    )
                return True

            cur = conn.execute(
                """
                UPDATE posts
                SET active_op_id = ?, active_op_kind = ?, updated_at = ?
                WHERE id = ? AND active_op_id IS NULL
                """,
                (op_id, op_kind, now, post_id),
            )
            return cur.rowcount == 1

    def finish_operation(self, post_id: int, op_id: str) -> None:
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE posts
                SET active_op_id = NULL, active_op_kind = NULL, updated_at = ?
                WHERE id = ? AND active_op_id = ?
                """,
                (now, post_id, op_id),
            )

    def recover_interrupted_state(self) -> dict[str, list[int]]:
        """Called on startup: mark interrupted ops/publishing safely without auto-retry."""
        now = utc_now_iso()
        report: dict[str, list[int]] = {
            "publishing_to_unknown": [],
            "aborted_ops_posts": [],
            "aborted_usage_ids": [],
        }
        with self.transaction() as conn:
            pub_rows = conn.execute(
                "SELECT id FROM posts WHERE status = ?", (str(PostStatus.PUBLISHING),)
            ).fetchall()
            for r in pub_rows:
                pid = int(r["id"])
                report["publishing_to_unknown"].append(pid)
                conn.execute(
                    """
                    UPDATE posts
                    SET status = ?,
                        delivery_attempt_id = COALESCE(delivery_attempt_id, ?),
                        delivery_error = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        str(PostStatus.DELIVERY_UNKNOWN),
                        uuid.uuid4().hex[:8],
                        "Process restarted during Telegram publish; manual verification required.",
                        now,
                        pid,
                    ),
                )

            op_rows = conn.execute(
                "SELECT id FROM posts WHERE active_op_id IS NOT NULL"
            ).fetchall()
            for r in op_rows:
                pid = int(r["id"])
                report["aborted_ops_posts"].append(pid)
                conn.execute(
                    """
                    UPDATE posts
                    SET active_op_id = NULL, active_op_kind = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (now, pid),
                )

            u_rows = conn.execute(
                "SELECT id FROM api_usage WHERE status = ?", (str(UsageStatus.RESERVED),)
            ).fetchall()
            for r in u_rows:
                uid = int(r["id"])
                report["aborted_usage_ids"].append(uid)
                conn.execute(
                    """
                    UPDATE api_usage
                    SET status = ?, error_text = 'Process restarted before settlement', updated_at = ?
                    WHERE id = ?
                    """,
                    (str(UsageStatus.ABORTED_ON_RESTART), now, uid),
                )
        return report

    # ---- Memory & Archive ----

    def add_memory_item(
        self,
        category: str,
        scope: str,
        content: str,
        post_id: int | None = None,
    ) -> int:
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO memory_items(category, scope, post_id, content, active, created_at)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (category, scope, post_id, content.strip(), now),
            )
            return int(cur.lastrowid)

    def get_memory_items(
        self,
        scope: str | None = None,
        category: str | None = None,
        post_id: int | None = None,
        active_only: bool = True,
    ) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if active_only:
            clauses.append("active = 1")
        if scope:
            clauses.append("scope = ?")
            params.append(scope)
        if category:
            clauses.append("category = ?")
            params.append(category)
        if post_id is not None:
            clauses.append("post_id = ?")
            params.append(post_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM memory_items {where} ORDER BY id ASC", tuple(params)
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_archive_post(
        self,
        channel_post_id: int,
        published_at: str,
        text: str,
        tags: list[str],
        views: int | None = None,
        reactions: dict[str, int] | None = None,
        source: str = "import",
        channel_id: str = "",
    ) -> bool:
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO published_archive(
                    channel_id, channel_post_id, published_at, text, tags_json,
                    views, reactions_json, source, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_post_id) DO UPDATE SET
                    channel_id = CASE
                        WHEN excluded.channel_id != '' THEN excluded.channel_id
                        ELSE published_archive.channel_id
                    END,
                    views = COALESCE(excluded.views, published_archive.views),
                    reactions_json = CASE
                        WHEN excluded.reactions_json != '{}' THEN excluded.reactions_json
                        ELSE published_archive.reactions_json
                    END
                """,
                (
                    channel_id,
                    channel_post_id,
                    published_at,
                    text,
                    json.dumps(tags, ensure_ascii=False),
                    views,
                    json.dumps(reactions or {}, ensure_ascii=False),
                    source,
                    now,
                ),
            )
            return cur.rowcount > 0

    def list_archive(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM published_archive ORDER BY published_at DESC, channel_post_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            result = []
            for r in rows:
                d = dict(r)
                d["tags"] = json.loads(d.pop("tags_json") or "[]")
                d["reactions"] = json.loads(d.pop("reactions_json") or "{}")
                result.append(d)
            return result

    def update_message_reactions(
        self,
        channel_message_id: int,
        reactions: dict[str, int],
        *,
        channel_id: str | None = None,
    ) -> int:
        """Exact message ID + optional channel_id matching; never uses substring LIKE (R08)."""
        now = utc_now_iso()
        target_mid = int(channel_message_id)
        rjson = json.dumps(reactions, ensure_ascii=False)
        updated_posts = 0
        with self.transaction() as conn:
            if channel_id:
                rows = conn.execute(
                    """
                    SELECT id, published_media_ids_json, published_text_message_id
                    FROM posts
                    WHERE status = ? AND target_channel = ?
                    """,
                    (str(PostStatus.PUBLISHED), channel_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, published_media_ids_json, published_text_message_id
                    FROM posts
                    WHERE status = ?
                    """,
                    (str(PostStatus.PUBLISHED),),
                ).fetchall()

            for r in rows:
                text_mid = r["published_text_message_id"]
                media_mids = [int(x) for x in json.loads(r["published_media_ids_json"] or "[]")]
                if (text_mid is not None and int(text_mid) == target_mid) or (target_mid in media_mids):
                    conn.execute(
                        "UPDATE posts SET reactions_json = ?, updated_at = ? WHERE id = ?",
                        (rjson, now, int(r["id"])),
                    )
                    updated_posts += 1

            if channel_id:
                conn.execute(
                    """
                    UPDATE published_archive
                    SET reactions_json = ?
                    WHERE channel_post_id = ? AND (channel_id = ? OR channel_id = '')
                    """,
                    (rjson, target_mid, channel_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE published_archive
                    SET reactions_json = ?
                    WHERE channel_post_id = ?
                    """,
                    (rjson, target_mid),
                )
        return updated_posts

    # ---- API Usage & Budget Queries (R09) ----

    def reserve_usage(
        self,
        operation_id: str,
        post_id: int | None,
        kind: str,
        provider: str,
        model: str,
        estimated_usd: float,
    ) -> None:
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO api_usage(
                    operation_id, post_id, kind, provider, model, status,
                    estimated_usd, is_estimated, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    operation_id,
                    post_id,
                    kind,
                    provider,
                    model,
                    str(UsageStatus.RESERVED),
                    estimated_usd,
                    now,
                    now,
                ),
            )

    def settle_usage(
        self,
        operation_id: str,
        actual_usd: float,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        *,
        is_estimated: bool = True,
    ) -> None:
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE api_usage
                SET status = ?, actual_usd = ?, is_estimated = ?,
                    input_tokens = ?, output_tokens = ?, updated_at = ?
                WHERE operation_id = ?
                """,
                (
                    str(UsageStatus.SETTLED),
                    actual_usd,
                    1 if is_estimated else 0,
                    input_tokens,
                    output_tokens,
                    now,
                    operation_id,
                ),
            )

    def fail_usage(self, operation_id: str, error_text: str, actual_usd: float = 0.0) -> None:
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE api_usage
                SET status = ?, actual_usd = ?, error_text = ?, updated_at = ?
                WHERE operation_id = ?
                """,
                (str(UsageStatus.FAILED), actual_usd, error_text[:500], now, operation_id),
            )

    def mark_usage_unknown(self, operation_id: str, error_text: str) -> None:
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE api_usage
                SET status = ?, error_text = ?, updated_at = ?
                WHERE operation_id = ?
                """,
                (str(UsageStatus.UNKNOWN_PENDING_RECONCILE), error_text[:500], now, operation_id),
            )

    def get_monthly_spend_usd(self, year_month: str) -> float:
        prefix = f"{year_month}%"
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(
                    CASE
                        WHEN status = 'settled' THEN COALESCE(actual_usd, estimated_usd)
                        WHEN status IN ('reserved', 'unknown_pending_reconcile', 'aborted_on_restart')
                            THEN estimated_usd
                        WHEN status = 'failed' THEN COALESCE(actual_usd, 0.0)
                        ELSE 0.0
                    END
                ), 0.0) AS total
                FROM api_usage
                WHERE created_at LIKE ?
                """,
                (prefix,),
            ).fetchone()
            return float(row["total"])

    def get_post_spend_usd(self, post_id: int) -> float:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(
                    CASE
                        WHEN status = 'settled' THEN COALESCE(actual_usd, estimated_usd)
                        WHEN status IN ('reserved', 'unknown_pending_reconcile', 'aborted_on_restart')
                            THEN estimated_usd
                        WHEN status = 'failed' THEN COALESCE(actual_usd, 0.0)
                        ELSE 0.0
                    END
                ), 0.0) AS total
                FROM api_usage
                WHERE post_id = ?
                """,
                (post_id,),
            ).fetchone()
            return float(row["total"])

    # ---- Export ----

    def export_memory_and_archive(self) -> dict[str, Any]:
        with self.connect() as conn:
            settings_rows = conn.execute("SELECT key, value, updated_at FROM settings ORDER BY key").fetchall()
        return {
            "exported_at": utc_now_iso(),
            "schema_version": self.get_schema_version(),
            "memory_items": self.get_memory_items(active_only=False),
            "published_archive": self.list_archive(limit=1000),
            "settings": [dict(r) for r in settings_rows],
        }
