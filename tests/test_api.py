"""
Phase 1 API & upload validation tests (isolated temporary DB & uploads dir).
"""

from __future__ import annotations

import io
import struct
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import app.config as cfg
import app.db as db
from app.main import app


def make_minimal_wav_bytes(duration_sec: float = 0.1, sample_rate: int = 16000) -> bytes:
    n_samples = int(duration_sec * sample_rate)
    data_size = n_samples * 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        sample_rate,
        sample_rate * 2,
        2,
        16,
        b"data",
        data_size,
    )
    return header + (b"\x00\x00" * n_samples)


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "jobs.db"
    up_dir = tmp_path / "uploads"
    up_dir.mkdir()
    monkeypatch.setattr(cfg, "DATABASE_FILE", db_file)
    monkeypatch.setattr(cfg, "UPLOAD_DIR", up_dir)
    monkeypatch.setattr("app.main.UPLOAD_DIR", up_dir)
    monkeypatch.setattr(cfg, "ALLOW_LOCAL_SYNC_FALLBACK", False)
    monkeypatch.setattr("app.main.ALLOW_LOCAL_SYNC_FALLBACK", False)
    monkeypatch.setattr(cfg, "SINGLE_USER_MODE", True)
    from app.rate_limit import rate_limiter
    rate_limiter.reset()
    db.init_database()
    return tmp_path, up_dir


def test_health_endpoint(isolated_env):
    with TestClient(app) as client:
        res = client.get("/health")
        assert res.status_code == 200
        body = res.json()
        assert body["status"] in {"ok", "degraded"}
        assert body["services"]["sqlite"]["status"] == "ok"


def test_upload_rejects_empty_file(isolated_env):
    with TestClient(app) as client:
        res = client.post(
            "/upload",
            files={"file": ("empty.wav", io.BytesIO(b""), "audio/wav")},
        )
        assert res.status_code == 400
        assert "empty" in res.json()["detail"].lower()


def test_upload_rejects_spoofed_mime_header(isolated_env):
    _, up_dir = isolated_env
    with TestClient(app) as client:
        res = client.post(
            "/upload",
            files={"file": ("fake.wav", io.BytesIO(b"not a real wave file at all"), "audio/wav")},
        )
        assert res.status_code == 400
        assert list(up_dir.iterdir()) == []


def test_upload_rejects_unsupported_extension(isolated_env):
    with TestClient(app) as client:
        res = client.post(
            "/upload",
            files={"file": ("notes.txt", io.BytesIO(b"hello"), "text/plain")},
        )
        assert res.status_code == 400


def test_upload_returns_503_and_marks_failed_when_queue_down(isolated_env):
    _, up_dir = isolated_env
    wav = make_minimal_wav_bytes()
    with patch("workers.tasks.process_audio_task.delay", side_effect=ConnectionError("Redis down")):
        with TestClient(app) as client:
            res = client.post(
                "/upload",
                files={"file": ("meeting.wav", io.BytesIO(wav), "audio/wav")},
            )
            assert res.status_code == 503
            # Temp upload must be cleaned up
            assert list(up_dir.iterdir()) == []
            jobs = client.get("/jobs").json()
            assert len(jobs) == 1
            assert jobs[0]["status"] == "failed"


def test_upload_success_and_duplicate_dedup(isolated_env):
    wav = make_minimal_wav_bytes()
    mock_task = MagicMock(id="celery-task-123")
    with patch("workers.tasks.process_audio_task.delay", return_value=mock_task) as delay_mock:
        with TestClient(app) as client:
            r1 = client.post("/upload", files={"file": ("standup.wav", io.BytesIO(wav), "audio/wav")})
            assert r1.status_code == 202
            d1 = r1.json()
            assert d1["status"] == "queued"

            r2 = client.post("/upload", files={"file": ("standup_copy.wav", io.BytesIO(wav), "audio/wav")})
            assert r2.status_code == 202
            d2 = r2.json()
            assert d2["duplicate_of"] == d1["job_id"]
            assert delay_mock.call_count == 1


def test_status_missing_job_returns_404(isolated_env):
    with TestClient(app) as client:
        res = client.get("/status/non-existent-id")
        assert res.status_code == 404
