"""
Phase 2A regression tests for P1 reliability, health checks, config sync,
X-Meeting-ID propagation, and ReviewUpdateRequest schema validation.
"""

from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import config, db  # noqa: E402
from app.main import app  # noqa: E402
from workers.celery_app import celery_app  # noqa: E402
from workers.tasks import cleanup_old_uploads, process_audio_task  # noqa: E402


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    test_db = tmp_path / "phase2a_test.db"
    test_uploads = tmp_path / "uploads"
    test_uploads.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "DATABASE_FILE", test_db)
    monkeypatch.setattr(config, "UPLOAD_DIR", test_uploads)
    monkeypatch.setattr("app.main.UPLOAD_DIR", test_uploads)
    monkeypatch.setattr("workers.tasks.UPLOAD_DIR", test_uploads, raising=False)
    monkeypatch.setattr(config, "SINGLE_USER_MODE", True)
    from app.rate_limit import rate_limiter
    rate_limiter.reset()
    db.init_database()
    return {"db_path": test_db, "upload_dir": test_uploads}


def _make_wav_bytes() -> bytes:
    return b"RIFF" + b"\x24\x00\x00\x00" + b"WAVE" + b"fmt " + b"\x10\x00\x00\x00" + b"\x01\x00\x01\x00" + b"\x80\x3e\x00\x00" + b"\x00\x7d\x00\x00" + b"\x02\x00\x10\x00" + b"data" + b"\x00\x00\x00\x00"


# ---------------------------------------------------------------------------
# 1. Celery retry configuration & fail-fast behavior
# ---------------------------------------------------------------------------

def test_celery_autoretry_conflict_removed():
    assert not celery_app.conf.get("task_autoretry_for"), (
        "task_autoretry_for must not be globally set to (Exception,)"
    )


@pytest.mark.parametrize("exc_cls", [ValueError, FileNotFoundError])
def test_process_audio_task_fails_immediately_on_non_retryable(isolated_env, exc_cls):
    job_id = str(uuid.uuid4())
    db.save_job(job_id=job_id, filename="bad.wav", task_id="t1")

    with patch("workers.tasks.run_audio_pipeline", side_effect=exc_cls("bad input")):
        with patch.object(process_audio_task, "retry") as mock_retry:
            with pytest.raises(exc_cls):
                process_audio_task.run("nonexistent.wav", job_id)
            mock_retry.assert_not_called()

    job = db.get_job(job_id)
    assert job["status"] == "failed"
    assert "Invalid audio or input error" in job["error"]


def test_process_audio_task_retries_transient_error(isolated_env):
    job_id = str(uuid.uuid4())
    db.save_job(job_id=job_id, filename="transient.wav", task_id="t2")

    class RetrySentinel(Exception):
        pass

    with patch("workers.tasks.run_audio_pipeline", side_effect=ConnectionError("Ollama down")):
        with patch.object(process_audio_task, "retry", side_effect=RetrySentinel()) as mock_retry:
            with pytest.raises(RetrySentinel):
                process_audio_task.run("transient.wav", job_id)
            mock_retry.assert_called_once()

    job = db.get_job(job_id)
    assert job["status"] == "retrying"
    assert job["retry_count"] == 1


# ---------------------------------------------------------------------------
# 2. Automatic upload cleanup & active job protection
# ---------------------------------------------------------------------------

def test_celery_beat_schedules_cleanup_old_uploads():
    schedule = celery_app.conf.beat_schedule
    assert "cleanup-old-uploads-daily" in schedule
    entry = schedule["cleanup-old-uploads-daily"]
    assert entry["task"] == "workers.tasks.cleanup_old_uploads"


def test_cleanup_old_uploads_protects_active_and_handles_errors(isolated_env, monkeypatch):
    upload_dir = isolated_env["upload_dir"]
    import workers.tasks as tasks_mod

    # Patch UPLOAD_DIR inside workers.tasks cleanup function import
    monkeypatch.setattr(config, "UPLOAD_DIR", upload_dir)

    active_id = "active-job-1"
    completed_id = "done-job-2"
    db.save_job(job_id=active_id, filename="a.wav", task_id="ta", status="processing")
    db.save_job(job_id=completed_id, filename="b.wav", task_id="tb", status="completed")

    active_file = upload_dir / f"{active_id}_a.wav"
    stale_file = upload_dir / f"{completed_id}_b.wav"
    err_file = upload_dir / "orphan_locked.wav"
    for f in (active_file, stale_file, err_file):
        f.write_bytes(b"data")
        old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).timestamp()
        os.utime(f, (old_ts, old_ts))

    orig_unlink = Path.unlink

    def fake_unlink(self, *args, **kwargs):
        if self.name == "orphan_locked.wav":
            raise PermissionError("locked by test")
        return orig_unlink(self, *args, **kwargs)

    with patch.object(Path, "unlink", fake_unlink):
        result = tasks_mod.cleanup_old_uploads(days=7)

    assert active_file.exists(), "Active job upload must never be deleted"
    assert not stale_file.exists(), "Old completed job upload should be deleted"
    assert result["deleted_count"] == 1
    assert result["skipped_active"] == 1
    assert len(result["errors"]) == 1
    assert "orphan_locked.wav" in result["errors"][0]


# ---------------------------------------------------------------------------
# 3. Stale-job recovery
# ---------------------------------------------------------------------------

def test_recover_stale_jobs_and_idempotency(isolated_env):
    stale_proc = "stale-proc"
    stale_retry = "stale-retry"
    recent_proc = "recent-proc"
    completed_job = "done-job"

    db.save_job(job_id=stale_proc, filename="s1.wav", task_id="1", status="processing")
    db.save_job(job_id=stale_retry, filename="s2.wav", task_id="2", status="retrying")
    db.save_job(job_id=recent_proc, filename="r1.wav", task_id="3", status="processing")
    db.save_job(job_id=completed_job, filename="c1.wav", task_id="4", status="completed")

    old_iso = (datetime.now(timezone.utc) - timedelta(minutes=45)).isoformat()
    recent_iso = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    db.update_job(stale_proc, updated_at=old_iso)
    db.update_job(stale_retry, updated_at=old_iso)
    db.update_job(recent_proc, updated_at=recent_iso)

    first_count = db.recover_stale_jobs(stale_minutes=30)
    assert first_count == 2

    assert db.get_job(stale_proc)["status"] == "failed"
    assert db.get_job(stale_retry)["status"] == "failed"
    assert db.get_job(recent_proc)["status"] == "processing"
    assert db.get_job(completed_job)["status"] == "completed"

    # Idempotent on repeated execution
    second_count = db.recover_stale_jobs(stale_minutes=30)
    assert second_count == 0


# ---------------------------------------------------------------------------
# 4. Real health checks
# ---------------------------------------------------------------------------

def test_health_check_ok_degraded_and_unavailable(isolated_env):
    client = TestClient(app)

    # Healthy
    with (
        patch("app.main._check_sqlite", return_value={"status": "ok"}),
        patch("app.main._check_redis", return_value={"status": "ok"}),
        patch("app.main._check_celery", return_value={"status": "ok", "workers": ["w1"]}),
        patch("app.main._check_ollama", new=AsyncMock(return_value={"status": "ok"})),
    ):
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["services"]["celery"]["workers"] == ["w1"]

    # Degraded (Redis/Celery down, SQLite ok)
    with (
        patch("app.main._check_sqlite", return_value={"status": "ok"}),
        patch("app.main._check_redis", return_value={"status": "unavailable", "error": "refused"}),
        patch("app.main._check_celery", return_value={"status": "unavailable", "workers": []}),
        patch("app.main._check_ollama", new=AsyncMock(return_value={"status": "ok"})),
    ):
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "degraded"
        assert body["services"]["redis"]["status"] == "unavailable"

    # Unavailable (SQLite down -> 503)
    with (
        patch("app.main._check_sqlite", return_value={"status": "unavailable", "error": "db locked"}),
        patch("app.main._check_redis", return_value={"status": "ok"}),
        patch("app.main._check_celery", return_value={"status": "ok", "workers": ["w1"]}),
        patch("app.main._check_ollama", new=AsyncMock(return_value={"status": "ok"})),
    ):
        resp = client.get("/health")
        assert resp.status_code == 503
        body = resp.json()
        assert body["status"] == "unavailable"


# ---------------------------------------------------------------------------
# 5. X-Meeting-ID propagation
# ---------------------------------------------------------------------------

def test_x_meeting_id_propagation_and_filter(isolated_env):
    client = TestClient(app)
    fake_task = MagicMock()
    fake_task.id = "celery-id-123"

    with patch("workers.tasks.process_audio_task.delay", return_value=fake_task):
        resp = client.post(
            "/upload",
            files={"file": ("meeting.wav", _make_wav_bytes(), "audio/wav")},
            headers={"X-Meeting-ID": "mtg-2026-001"},
        )

    assert resp.status_code == 202
    data = resp.json()
    assert data["meeting_id"] == "mtg-2026-001"
    job_id = data["job_id"]

    status_resp = client.get(f"/status/{job_id}")
    assert status_resp.status_code == 200
    assert status_resp.json()["meeting_id"] == "mtg-2026-001"

    jobs_resp = client.get("/jobs", params={"meeting_id": "mtg-2026-001"})
    assert jobs_resp.status_code == 200
    assert len(jobs_resp.json()) == 1
    assert jobs_resp.json()[0]["job_id"] == job_id

    other_resp = client.get("/jobs", params={"meeting_id": "mtg-other"})
    assert other_resp.status_code == 200
    assert other_resp.json() == []


# ---------------------------------------------------------------------------
# 6. ReviewUpdateRequest schema validation
# ---------------------------------------------------------------------------

def test_review_update_request_validation(isolated_env):
    client = TestClient(app)
    job_id = str(uuid.uuid4())
    db.save_job(job_id=job_id, filename="rev.wav", task_id="tr", status="completed")

    # Valid payload
    valid_payload = {
        "summary": {"executive_summary": "Aligned on Phase 2A."},
        "minutes": {"next_steps": ["Run tests"]},
        "tasks": [{"assignee": "Alice", "task": "Verify health endpoint", "confidence": 0.9}],
        "decisions": [{"decision": "Use typed Pydantic schemas", "status": "approved"}],
    }
    ok_resp = client.put(f"/meetings/{job_id}/review", json=valid_payload)
    assert ok_resp.status_code == 200
    assert ok_resp.json()["user_edits"]["tasks"][0]["assignee"] == "Alice"

    # Invalid task (empty assignee + out-of-range confidence)
    bad_task_resp = client.put(
        f"/meetings/{job_id}/review",
        json={"tasks": [{"assignee": "   ", "task": "Do work", "confidence": 1.8}]},
    )
    assert bad_task_resp.status_code == 422

    # Invalid decision (empty decision + invalid status)
    bad_decision_resp = client.put(
        f"/meetings/{job_id}/review",
        json={"decisions": [{"decision": "", "status": "unknown_status"}]},
    )
    assert bad_decision_resp.status_code == 422


# ---------------------------------------------------------------------------
# 7. .env.example synchronization
# ---------------------------------------------------------------------------

def test_env_example_matches_config_defaults():
    env_text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for expected_line in [
        "WHISPER_LANGUAGE=auto",
        "OLLAMA_MODEL=qwen3.5:4b",
        "OLLAMA_MAX_CONCURRENCY=2",
        "API_HOST=127.0.0.1",
        "ALLOW_LOCAL_SYNC_FALLBACK=False",
        "RETAIN_AUDIO_ON_FAILURE=False",
        "STALE_JOB_MINUTES=30",
    ]:
        assert expected_line in env_text


# ---------------------------------------------------------------------------
# 8. Phase 2A Final Closure: bounded publish retries, Ollama diagnostics, README
# ---------------------------------------------------------------------------

def test_celery_bounded_publish_retry_policy():
    assert celery_app.conf.task_publish_retry is True
    assert celery_app.conf.task_publish_retry_policy["max_retries"] == 1
    assert celery_app.conf.broker_transport_options["max_retries"] == 1
    assert celery_app.conf.result_backend_transport_options["retry_policy"]["max_retries"] == 0
    assert celery_app.conf.redis_socket_connect_timeout <= 1.0


def test_upload_returns_503_promptly_when_broker_unreachable(isolated_env, monkeypatch):
    import time

    monkeypatch.setattr(config, "ALLOW_LOCAL_SYNC_FALLBACK", False)
    monkeypatch.setattr("app.main.ALLOW_LOCAL_SYNC_FALLBACK", False)
    monkeypatch.setattr(celery_app.conf, "broker_url", "redis://127.0.0.1:59999/0")
    monkeypatch.setattr(celery_app.conf, "result_backend", "redis://127.0.0.1:59999/0")

    client = TestClient(app)
    t0 = time.perf_counter()
    resp = client.post(
        "/upload",
        files={"file": ("fast_fail.wav", _make_wav_bytes(), "audio/wav")},
    )
    elapsed = time.perf_counter() - t0

    assert resp.status_code == 503
    assert elapsed < 5.0, f"Expected <5s 503 failure, got {elapsed:.2f}s"
    assert list(isolated_env["upload_dir"].iterdir()) == []
    jobs = db.list_jobs(limit=5)
    assert len(jobs) == 1
    assert jobs[0]["status"] == "failed"


def test_ollama_health_error_is_informative(isolated_env):
    import httpx

    client = TestClient(app)
    with (
        patch("app.main._check_sqlite", return_value={"status": "ok"}),
        patch("app.main._check_redis", return_value={"status": "ok"}),
        patch("app.main._check_celery", return_value={"status": "ok", "workers": ["w1"]}),
        patch("httpx.AsyncClient.get", side_effect=httpx.ConnectError("")),
    ):
        resp = client.get("/health")
        assert resp.status_code == 200
        ollama_info = resp.json()["services"]["ollama"]
        assert ollama_info["status"] == "unavailable"
        assert "ConnectError" in ollama_info["error"]
        assert len(ollama_info["error"]) > len("ConnectError")


def test_readme_commands_match_config():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for expected in [
        ".env.example",
        "docker compose up -d redis",
        "celery -A workers.celery_app worker --loglevel=info --pool=solo",
        "celery -A workers.celery_app beat --loglevel=info",
        "uvicorn app.main:app --host 127.0.0.1 --port 8000",
        "61/61",
    ]:
        assert expected in readme
