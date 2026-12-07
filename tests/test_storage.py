"""
Phase 1 SQLite storage, WAL concurrency, and FTS5 isolation tests.
"""

from __future__ import annotations

import concurrent.futures
from pathlib import Path

import pytest

import app.config as cfg
import app.db as db


@pytest.fixture()
def temp_db(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "test_jobs.db"
    monkeypatch.setattr(cfg, "DATABASE_FILE", db_file)
    db.init_database()
    return db_file


def test_save_get_update_job(temp_db):
    db.save_job("job-1", "test.wav", "task-1", status="queued", file_hash="abc123")
    job = db.get_job("job-1")
    assert job is not None
    assert job["filename"] == "test.wav"
    assert job["status"] == "queued"

    db.update_job("job-1", status="processing", progress="transcribing")
    assert db.get_job("job-1")["progress"] == "transcribing"


def test_concurrent_updates_with_wal(temp_db):
    for i in range(10):
        db.save_job(f"job-{i}", f"m{i}.wav", f"t-{i}", status="queued")

    def _worker(idx: int):
        db.update_job(f"job-{idx}", status="completed", progress="completed")
        return db.get_job(f"job-{idx}")["status"]

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(_worker, range(10)))
    assert all(r == "completed" for r in results)


def test_fts5_meeting_isolation(temp_db):
    db.save_job("m1", "a.wav", "t1")
    db.save_job("m2", "b.wav", "t2")
    db.index_transcript_segments(
        "m1",
        [{"start": 0.0, "end": 5.0, "text": "Alice will deploy PostgreSQL on Friday."}],
        "Alice will deploy PostgreSQL on Friday.",
    )
    db.index_transcript_segments(
        "m2",
        [{"start": 0.0, "end": 5.0, "text": "Bob will redesign the mobile dashboard."}],
        "Bob will redesign the mobile dashboard.",
    )

    hits_m1 = db.search_transcript_fts("m1", "PostgreSQL")
    assert len(hits_m1) == 1
    assert "Alice" in hits_m1[0]["content"]

    # Querying m2 for m1's topic must never leak m1's text
    hits_m2 = db.search_transcript_fts("m2", "PostgreSQL")
    assert all("Alice" not in h["content"] for h in hits_m2)
