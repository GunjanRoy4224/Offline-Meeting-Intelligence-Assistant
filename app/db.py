"""
Centralized SQLite storage, connection pooling/WAL setup, and FTS5 transcript search.
All connections use context-managed closing, busy_timeout, and WAL mode.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

import app.config as cfg

logger = logging.getLogger(__name__)

_EXTRA_COLUMNS = {
    "language": "TEXT",
    "output_language": "TEXT",
    "audio_duration_sec": "REAL",
    "segments_json": "TEXT",
    "summary_json": "TEXT",
    "minutes_json": "TEXT",
    "decisions_json": "TEXT",
    "timings_json": "TEXT",
    "warnings_json": "TEXT",
    "user_edits_json": "TEXT",
    "file_hash": "TEXT",
    "retry_count": "INTEGER DEFAULT 0",
    "meeting_id": "TEXT",
    "updated_at": "TEXT",
    "owner_id": "TEXT",
}


def _db_path() -> Path:
    return Path(cfg.DATABASE_FILE)


@contextmanager
def get_connection() -> Iterator[sqlite3.Connection]:
    """Yield a SQLite connection configured with WAL mode and busy_timeout."""
    db_file = _db_path()
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_file), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_database() -> None:
    """Create jobs table, migrate any missing columns, create indexes and FTS5 table."""
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                filename TEXT NOT NULL,
                status TEXT NOT NULL,
                task_id TEXT,
                transcript TEXT,
                tasks TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                completed_at TEXT,
                progress TEXT
            )
            """
        )
        existing_cols = {
            row["name"] for row in cur.execute("PRAGMA table_info(jobs)").fetchall()
        }
        for col_name, col_type in _EXTRA_COLUMNS.items():
            if col_name not in existing_cols:
                cur.execute(f"ALTER TABLE jobs ADD COLUMN {col_name} {col_type}")

        cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_file_hash ON jobs(file_hash)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_meeting_id ON jobs(meeting_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_owner_id ON jobs(owner_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_owner_created ON jobs(owner_id, created_at DESC)")

        # Non-destructive migration: assign legacy unowned records to local single-user owner
        cur.execute(
            "UPDATE jobs SET owner_id = ? WHERE owner_id IS NULL OR owner_id = ''",
            (cfg.LOCAL_DEFAULT_USER_ID,),
        )

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                failed_login_attempts INTEGER NOT NULL DEFAULT 0,
                locked_until TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_users_username ON users(username)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)")

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                expires_at TEXT NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sessions_token_hash ON sessions(token_hash)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id)")

        cur.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS transcript_fts USING fts5(
                job_id UNINDEXED,
                chunk_idx UNINDEXED,
                start_sec UNINDEXED,
                end_sec UNINDEXED,
                content
            )
            """
        )
    logger.info("Database initialized (WAL + FTS5)")


def save_job(
    job_id: str,
    filename: str,
    task_id: str,
    status: str = "queued",
    file_hash: Optional[str] = None,
    language: Optional[str] = None,
    output_language: Optional[str] = None,
    meeting_id: Optional[str] = None,
    owner_id: Optional[str] = None,
) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    resolved_owner = (owner_id or cfg.LOCAL_DEFAULT_USER_ID).strip()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO jobs (
                job_id, filename, task_id, status, created_at, updated_at, progress,
                file_hash, language, output_language, meeting_id, owner_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                filename,
                task_id,
                status,
                now_iso,
                now_iso,
                "queued",
                file_hash,
                language,
                output_language,
                meeting_id,
                resolved_owner,
            ),
        )


def get_job(job_id: str, owner_id: Optional[str] = None) -> Optional[dict[str, Any]]:
    with get_connection() as conn:
        if owner_id is not None:
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ? AND owner_id = ?",
                (job_id, owner_id),
            ).fetchone()
        else:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return dict(row) if row else None


def update_job(job_id: str, **kwargs: Any) -> None:
    if not kwargs:
        return
    allowed = {
        "filename", "status", "task_id", "transcript", "tasks", "error",
        "completed_at", "progress", "language", "output_language",
        "audio_duration_sec", "segments_json", "summary_json", "minutes_json",
        "decisions_json", "timings_json", "warnings_json", "user_edits_json",
        "file_hash", "retry_count", "meeting_id", "updated_at", "owner_id",
    }
    filtered = {k: v for k, v in kwargs.items() if k in allowed}
    if not filtered:
        return
    if "updated_at" not in filtered:
        filtered["updated_at"] = datetime.now(timezone.utc).isoformat()
    fields = ", ".join(f"{k} = ?" for k in filtered.keys())
    values = list(filtered.values()) + [job_id]
    with get_connection() as conn:
        conn.execute(f"UPDATE jobs SET {fields} WHERE job_id = ?", values)


def list_jobs(
    limit: int = 20,
    meeting_id: Optional[str] = None,
    owner_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if owner_id is not None:
        clauses.append("owner_id = ?")
        params.append(owner_id)
    if meeting_id:
        clauses.append("meeting_id = ?")
        params.append(meeting_id)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    with get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT job_id, filename, status, progress, language, output_language,
                   audio_duration_sec, meeting_id, created_at, completed_at
            FROM jobs
            {where_sql}
            ORDER BY created_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]


def count_active_jobs_for_owner(owner_id: str) -> int:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM jobs WHERE owner_id = ? AND status IN ('queued', 'processing', 'retrying')",
            (owner_id,),
        ).fetchone()
        return int(row["cnt"]) if row else 0


def delete_job(job_id: str, owner_id: str) -> bool:
    with get_connection() as conn:
        cur = conn.execute(
            "DELETE FROM jobs WHERE job_id = ? AND owner_id = ?",
            (job_id, owner_id),
        )
        if cur.rowcount == 0:
            return False
        conn.execute("DELETE FROM transcript_fts WHERE job_id = ?", (job_id,))
        return True


def get_active_job_ids() -> set[str]:
    """Return job IDs that are currently queued, processing, or retrying."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT job_id FROM jobs WHERE status IN ('queued', 'processing', 'retrying')"
        ).fetchall()
        return {row["job_id"] for row in rows}


def recover_stale_jobs(stale_minutes: int = 30) -> int:
    """Mark orphaned processing/retrying jobs older than stale_minutes as failed.

    Safe and idempotent to call multiple times on startup.
    """
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    threshold_seconds = max(0, int(stale_minutes)) * 60
    recovered = 0

    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT job_id, created_at, updated_at
            FROM jobs
            WHERE status IN ('processing', 'retrying')
            """
        ).fetchall()

        for row in rows:
            ts_str = row["updated_at"] or row["created_at"]
            if not ts_str:
                continue
            try:
                ts = datetime.fromisoformat(ts_str)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
            except ValueError:
                continue

            age_seconds = (now - ts).total_seconds()
            if age_seconds >= threshold_seconds:
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'failed',
                        progress = 'failed (stale recovery)',
                        error = ?,
                        completed_at = ?,
                        updated_at = ?
                    WHERE job_id = ? AND status IN ('processing', 'retrying')
                    """,
                    (
                        f"Job marked as failed during startup recovery after exceeding {stale_minutes} minutes without progress.",
                        now_iso,
                        now_iso,
                        row["job_id"],
                    ),
                )
                recovered += 1

    if recovered:
        logger.warning(f"Startup recovery marked {recovered} stale job(s) as failed.")
    return recovered


def find_existing_job_by_hash(
    file_hash: str,
    owner_id: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    if not file_hash:
        return None
    with get_connection() as conn:
        if owner_id is not None:
            row = conn.execute(
                """
                SELECT * FROM jobs
                WHERE file_hash = ? AND owner_id = ?
                  AND status IN ('queued', 'processing', 'retrying', 'completed')
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (file_hash, owner_id),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT * FROM jobs
                WHERE file_hash = ? AND status IN ('queued', 'processing', 'retrying', 'completed')
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (file_hash,),
            ).fetchone()
        return dict(row) if row else None


def index_transcript_segments(job_id: str, segments: list[dict[str, Any]], transcript: str) -> None:
    """Index timestamped Whisper segments (or fallback transcript chunks) into SQLite FTS5."""
    with get_connection() as conn:
        conn.execute("DELETE FROM transcript_fts WHERE job_id = ?", (job_id,))
        if segments:
            # Group segments into ~400-char passages while preserving start/end timestamps
            passages = []
            buf_text: list[str] = []
            buf_start = float(segments[0].get("start", 0.0))
            buf_end = float(segments[0].get("end", 0.0))
            for seg in segments:
                txt = str(seg.get("text", "")).strip()
                if not txt:
                    continue
                if buf_text and sum(len(x) for x in buf_text) + len(txt) > 450:
                    passages.append((buf_start, buf_end, " ".join(buf_text)))
                    buf_text = [txt]
                    buf_start = float(seg.get("start", 0.0))
                    buf_end = float(seg.get("end", 0.0))
                else:
                    buf_text.append(txt)
                    buf_end = float(seg.get("end", buf_end))
            if buf_text:
                passages.append((buf_start, buf_end, " ".join(buf_text)))
        else:
            passages = [
                (0.0, 0.0, transcript[i : i + 500])
                for i in range(0, len(transcript), 450)
                if transcript[i : i + 500].strip()
            ]

        for idx, (st, en, text) in enumerate(passages):
            conn.execute(
                "INSERT INTO transcript_fts (job_id, chunk_idx, start_sec, end_sec, content) VALUES (?, ?, ?, ?, ?)",
                (job_id, idx, st, en, text),
            )


def search_transcript_fts(
    job_id: str,
    query: str,
    limit: int = 5,
    owner_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Retrieve relevant passages for a single meeting only (strict job_id + optional owner_id isolation)."""
    import re

    tokens = re.findall(r"\w+", query.lower())
    if not tokens:
        return []
    fts_query = " OR ".join(f'"{t}"' for t in tokens[:12])
    with get_connection() as conn:
        if owner_id is not None:
            rows = conn.execute(
                """
                SELECT f.chunk_idx, f.start_sec, f.end_sec, f.content, bm25(transcript_fts) AS score
                FROM transcript_fts f
                JOIN jobs j ON f.job_id = j.job_id
                WHERE f.job_id = ? AND j.owner_id = ? AND transcript_fts MATCH ?
                ORDER BY score
                LIMIT ?
                """,
                (job_id, owner_id, fts_query, limit),
            ).fetchall()
            if rows:
                return [dict(r) for r in rows]
            fallback = conn.execute(
                """
                SELECT f.chunk_idx, f.start_sec, f.end_sec, f.content, 0.0 AS score
                FROM transcript_fts f
                JOIN jobs j ON f.job_id = j.job_id
                WHERE f.job_id = ? AND j.owner_id = ?
                ORDER BY f.chunk_idx ASC
                LIMIT ?
                """,
                (job_id, owner_id, limit),
            ).fetchall()
            return [dict(r) for r in fallback]

        rows = conn.execute(
            """
            SELECT chunk_idx, start_sec, end_sec, content, bm25(transcript_fts) AS score
            FROM transcript_fts
            WHERE job_id = ? AND transcript_fts MATCH ?
            ORDER BY score
            LIMIT ?
            """,
            (job_id, fts_query, limit),
        ).fetchall()
        if rows:
            return [dict(r) for r in rows]
        fallback = conn.execute(
            """
            SELECT chunk_idx, start_sec, end_sec, content, 0.0 AS score
            FROM transcript_fts
            WHERE job_id = ?
            ORDER BY chunk_idx ASC
            LIMIT ?
            """,
            (job_id, limit),
        ).fetchall()
        return [dict(r) for r in fallback]


# ---------------------------------------------------------------------------
# Users & Sessions (Phase 3 Multi-User Security)
# ---------------------------------------------------------------------------

def create_user(user_id: str, username: str, email: str, password_hash: str) -> dict[str, Any]:
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, username, email, password_hash, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, username, email, password_hash, now_iso, now_iso),
        )
    return {
        "user_id": user_id,
        "username": username,
        "email": email,
        "is_active": 1,
        "created_at": now_iso,
    }


def get_user_by_username(username: str) -> Optional[dict[str, Any]]:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE LOWER(username) = LOWER(?)",
            (username.strip(),),
        ).fetchone()
        return dict(row) if row else None


def get_user_by_email(email: str) -> Optional[dict[str, Any]]:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE LOWER(email) = LOWER(?)",
            (email.strip(),),
        ).fetchone()
        return dict(row) if row else None


def get_user_by_id(user_id: str) -> Optional[dict[str, Any]]:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return dict(row) if row else None


def update_user_login_state(
    user_id: str,
    failed_attempts: int,
    locked_until: Optional[str],
) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_connection() as conn:
        conn.execute(
            """
            UPDATE users
            SET failed_login_attempts = ?, locked_until = ?, updated_at = ?
            WHERE user_id = ?
            """,
            (failed_attempts, locked_until, now_iso, user_id),
        )


def create_session(session_id: str, user_id: str, token_hash: str, expires_at: str) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO sessions (session_id, user_id, token_hash, expires_at, revoked, created_at)
            VALUES (?, ?, ?, ?, 0, ?)
            """,
            (session_id, user_id, token_hash, expires_at, now_iso),
        )


def get_session_with_user(token_hash: str) -> Optional[dict[str, Any]]:
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT s.session_id, s.user_id, s.expires_at, s.revoked,
                   u.username, u.email, u.is_active
            FROM sessions s
            JOIN users u ON s.user_id = u.user_id
            WHERE s.token_hash = ?
            """,
            (token_hash,),
        ).fetchone()
        return dict(row) if row else None


def revoke_session(token_hash: str) -> None:
    with get_connection() as conn:
        conn.execute("UPDATE sessions SET revoked = 1 WHERE token_hash = ?", (token_hash,))


def revoke_user_sessions(user_id: str) -> None:
    with get_connection() as conn:
        conn.execute("UPDATE sessions SET revoked = 1 WHERE user_id = ?", (user_id,))
