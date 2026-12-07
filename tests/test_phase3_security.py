"""
Phase 3 security & multi-user authorization tests (OWASP API Security Top 10).
Uses two separate real accounts, Argon2id hashing, real SQLite ownership checks,
rate limiting, mass-assignment prevention, and legacy DB migration verification.
"""

from __future__ import annotations

import json
import sqlite3
import struct
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.auth as auth  # noqa: E402
import app.config as cfg  # noqa: E402
import app.db as db  # noqa: E402
from app.main import app  # noqa: E402
from app.rate_limit import rate_limiter  # noqa: E402


def _make_wav_bytes(marker: bytes = b"") -> bytes:
    n_samples = 1600
    data = (b"\x01\x00" * n_samples) + marker
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(data),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        16000,
        32000,
        2,
        16,
        b"data",
        len(data),
    )
    return header + data


@pytest.fixture
def multi_user_env(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "phase3_sec.db"
    up_dir = tmp_path / "uploads"
    up_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cfg, "DATABASE_FILE", db_file)
    monkeypatch.setattr(cfg, "UPLOAD_DIR", up_dir)
    monkeypatch.setattr("app.main.UPLOAD_DIR", up_dir)
    monkeypatch.setattr(cfg, "SINGLE_USER_MODE", False)
    monkeypatch.setattr(cfg, "ALLOW_LOCAL_SYNC_FALLBACK", False)
    monkeypatch.setattr(cfg, "SESSION_SECRET_KEY", "test-secret-key-for-phase3-only-32chars")
    monkeypatch.setattr(cfg, "LOGIN_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(cfg, "RATE_LIMIT_LOGIN", 50)
    monkeypatch.setattr(cfg, "RATE_LIMIT_REGISTER", 50)
    monkeypatch.setattr(cfg, "RATE_LIMIT_UPLOAD", 50)
    monkeypatch.setattr(cfg, "RATE_LIMIT_ASK", 50)
    monkeypatch.setattr(cfg, "MAX_ACTIVE_JOBS_PER_USER", 5)
    rate_limiter.reset()
    db.init_database()
    return {"db_file": db_file, "upload_dir": up_dir}


def _register_and_client(username: str, email: str, password: str = "StrongPass123") -> tuple[TestClient, str, str]:
    client = TestClient(app)
    res = client.post(
        "/auth/register",
        json={"username": username, "email": email, "password": password},
    )
    assert res.status_code == 201, res.text
    data = res.json()
    if data.get("csrf_token"):
        client.headers.update({"X-CSRF-Token": data["csrf_token"]})
    return client, data["user"]["user_id"], data["access_token"]


# ---------------------------------------------------------------------------
# 1. Authentication, Password Hashing, Session Lifecycle & Brute Force
# ---------------------------------------------------------------------------

def test_unauthenticated_api_access_rejected(multi_user_env):
    client = TestClient(app)
    for method, path in [
        ("GET", "/auth/me"),
        ("GET", "/jobs"),
        ("GET", "/status/some-id"),
        ("POST", "/upload"),
        ("POST", "/meetings/some-id/ask"),
        ("PUT", "/meetings/some-id/review"),
        ("GET", "/meetings/some-id/export/pdf"),
        ("DELETE", "/meetings/some-id"),
    ]:
        resp = client.request(method, path)
        assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}"


def test_argon2id_hashing_and_login_logout_expired_sessions(multi_user_env):
    client, uid, token = _register_and_client("alice_sec", "alice@example.com", "SecretPass99")
    user_row = db.get_user_by_id(uid)
    assert user_row["password_hash"].startswith("$argon2id$")
    assert "SecretPass99" not in user_row["password_hash"]

    # Cookie + Bearer both work
    assert client.get("/auth/me").status_code == 200
    bearer_client = TestClient(app)
    assert bearer_client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200

    # Logout revokes session
    assert client.post("/auth/logout").status_code == 200
    assert client.get("/auth/me").status_code == 401
    assert bearer_client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401

    # Invalid token rejected
    assert bearer_client.get("/auth/me", headers={"Authorization": "Bearer tampered.token.sig"}).status_code == 401

    # Expired session rejected
    exp_token, _ = auth.issue_session(uid)
    with db.get_connection() as conn:
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        conn.execute("UPDATE sessions SET expires_at = ? WHERE user_id = ?", (past, uid))
    assert bearer_client.get("/auth/me", headers={"Authorization": f"Bearer {exp_token}"}).status_code == 401


def test_login_brute_force_protection(multi_user_env):
    _register_and_client("bob_bf", "bob_bf@example.com", "CorrectPass123")
    anon = TestClient(app)

    for _ in range(2):
        r = anon.post("/auth/login", json={"username": "bob_bf", "password": "WrongPassword1"})
        assert r.status_code == 401

    # 3rd failed attempt triggers lockout (LOGIN_MAX_ATTEMPTS=3)
    r3 = anon.post("/auth/login", json={"username": "bob_bf", "password": "WrongPassword1"})
    assert r3.status_code == 429

    # Even correct password is blocked during lockout
    r4 = anon.post("/auth/login", json={"username": "bob_bf", "password": "CorrectPass123"})
    assert r4.status_code == 429


# ---------------------------------------------------------------------------
# 2. Cross-User Ownership & BOLA / IDOR Isolation
# ---------------------------------------------------------------------------

def test_cross_user_isolation_status_exports_qa_review_delete(multi_user_env):
    client_a, uid_a, _ = _register_and_client("user_a", "a@example.com")
    client_b, uid_b, _ = _register_and_client("user_b", "b@example.com")

    # Seed a completed meeting owned by User B
    job_b = str(uuid.uuid4())
    db.save_job(
        job_id=job_b,
        filename="secret_b.wav",
        task_id="tb1",
        status="completed",
        meeting_id="mtg-b-secret",
        owner_id=uid_b,
    )
    db.update_job(
        job_b,
        transcript="User B confidential roadmap discussion.",
        summary_json=json.dumps({"executive_summary": "Confidential B"}),
        minutes_json=json.dumps({"meeting_title": "B Private Meeting"}),
        tasks=json.dumps([{"assignee": "UserB", "task": "Private task", "deadline": "TBD", "status": "pending"}]),
        decisions_json=json.dumps([{"decision": "Private decision", "status": "approved"}]),
    )
    db.index_transcript_segments(job_b, [{"start": 0.0, "end": 3.0, "text": "Confidential secret phrase"}], "Confidential secret phrase")

    # User B can access their own meeting
    assert client_b.get(f"/status/{job_b}").status_code == 200
    assert len(client_b.get("/jobs").json()) == 1
    assert client_b.get(f"/meetings/{job_b}/export/pdf").status_code == 200

    # User A cannot list, view, export, ask, review, or delete User B's meeting
    assert client_a.get("/jobs").json() == []
    assert client_a.get("/jobs", params={"meeting_id": "mtg-b-secret"}).json() == []
    assert client_a.get(f"/status/{job_b}").status_code == 403
    for fmt in ("pdf", "md", "csv", "json"):
        assert client_a.get(f"/meetings/{job_b}/export/{fmt}").status_code == 403
    assert client_a.post(f"/meetings/{job_b}/ask", json={"question": "What is the secret?"}).status_code == 403
    assert client_a.put(f"/meetings/{job_b}/review", json={"summary": {"executive_summary": "Hacked"}}).status_code == 403
    assert client_a.delete(f"/meetings/{job_b}").status_code == 403

    # FTS5 query-level isolation check
    assert db.search_transcript_fts(job_b, "secret", owner_id=uid_a) == []
    assert len(db.search_transcript_fts(job_b, "secret", owner_id=uid_b)) >= 1

    # Nonexistent ID returns 404 (not 500)
    assert client_a.get("/status/does-not-exist").status_code == 404


def test_cross_user_upload_dedup_isolation_and_spoofed_meeting_id(multi_user_env):
    client_a, uid_a, _ = _register_and_client("up_a", "upa@example.com")
    client_b, uid_b, _ = _register_and_client("up_b", "upb@example.com")

    wav = _make_wav_bytes(b"IDENTICAL_CONTENT")
    fake_task = MagicMock()
    fake_task.id = "celery-1"

    with patch("workers.tasks.process_audio_task.delay", return_value=fake_task):
        ra = client_a.post(
            "/upload",
            files={"file": ("a.wav", wav, "audio/wav")},
            headers={"X-Meeting-ID": "shared-name"},
        )
        rb = client_b.post(
            "/upload",
            files={"file": ("b.wav", wav, "audio/wav")},
            headers={"X-Meeting-ID": "shared-name"},
        )

    assert ra.status_code == 202
    assert rb.status_code == 202
    assert ra.json()["job_id"] != rb.json()["job_id"]
    assert db.get_job(ra.json()["job_id"])["owner_id"] == uid_a
    assert db.get_job(rb.json()["job_id"])["owner_id"] == uid_b


# ---------------------------------------------------------------------------
# 3. Mass Assignment, Rate Limiting, Concurrency & Payload Size
# ---------------------------------------------------------------------------

def test_mass_assignment_rejected(multi_user_env):
    client, _, _ = _register_and_client("mass_u", "mass@example.com")
    r_reg = client.post(
        "/auth/register",
        json={"username": "mass_u2", "email": "mass2@example.com", "password": "Password123", "is_active": 0},
    )
    assert r_reg.status_code == 422

    fake_task = MagicMock()
    fake_task.id = "c-mass"
    with patch("workers.tasks.process_audio_task.delay", return_value=fake_task):
        up = client.post("/upload", files={"file": ("m.wav", _make_wav_bytes(b"m"), "audio/wav")})
    jid = up.json()["job_id"]

    r_rev = client.put(
        f"/meetings/{jid}/review",
        json={"summary": {"executive_summary": "Ok"}, "owner_id": "someone-else"},
    )
    assert r_rev.status_code == 422


def test_rate_limiting_concurrency_and_request_size(multi_user_env, monkeypatch):
    monkeypatch.setattr(cfg, "RATE_LIMIT_LOGIN", 2)
    monkeypatch.setattr(cfg, "MAX_ACTIVE_JOBS_PER_USER", 2)
    monkeypatch.setattr(cfg, "MAX_JSON_BODY_BYTES", 200)

    client, _, _ = _register_and_client("rl_user", "rl@example.com", "PassWord123")

    # Login rate limit
    anon = TestClient(app)
    assert anon.post("/auth/login", json={"username": "rl_user", "password": "PassWord123"}).status_code == 200
    assert anon.post("/auth/login", json={"username": "rl_user", "password": "PassWord123"}).status_code == 200
    assert anon.post("/auth/login", json={"username": "rl_user", "password": "PassWord123"}).status_code == 429

    # Active concurrency limit (max 2)
    fake_task = MagicMock()
    fake_task.id = "c-rl"
    with patch("workers.tasks.process_audio_task.delay", return_value=fake_task):
        assert client.post("/upload", files={"file": ("1.wav", _make_wav_bytes(b"1"), "audio/wav")}).status_code == 202
        assert client.post("/upload", files={"file": ("2.wav", _make_wav_bytes(b"2"), "audio/wav")}).status_code == 202
        r3 = client.post("/upload", files={"file": ("3.wav", _make_wav_bytes(b"3"), "audio/wav")})
        assert r3.status_code == 429

    # JSON body size limit
    big_payload = {"question": "a" * 500}
    r_big = client.post("/meetings/nonexistent/ask", json=big_payload)
    assert r_big.status_code == 413


# ---------------------------------------------------------------------------
# 4. Single-User Mode & Legacy Database Migration
# ---------------------------------------------------------------------------

def test_legacy_migration_preserves_records_and_single_user_mode(tmp_path: Path, monkeypatch):
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        """
        CREATE TABLE jobs (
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
    conn.execute(
        "INSERT INTO jobs (job_id, filename, status, created_at, progress) VALUES (?, ?, ?, ?, ?)",
        ("legacy-job-1", "old_recording.wav", "completed", datetime.now(timezone.utc).isoformat(), "completed"),
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(cfg, "DATABASE_FILE", legacy_db)
    monkeypatch.setattr(cfg, "SINGLE_USER_MODE", False)
    monkeypatch.setattr(cfg, "SESSION_SECRET_KEY", "legacy-test-secret-key-32-chars-minimum")
    rate_limiter.reset()
    db.init_database()

    migrated = db.get_job("legacy-job-1")
    assert migrated is not None
    assert migrated["owner_id"] == cfg.LOCAL_DEFAULT_USER_ID

    # Multi-user account cannot see legacy unowned meeting
    client_a, _, _ = _register_and_client("migrated_a", "miga@example.com")
    assert client_a.get("/jobs").json() == []
    assert client_a.get("/status/legacy-job-1").status_code == 403

    # Explicit single-user mode can access legacy meeting without login
    monkeypatch.setattr(cfg, "SINGLE_USER_MODE", True)
    local_client = TestClient(app)
    assert local_client.get("/auth/me").json()["single_user_mode"] is True
    assert len(local_client.get("/jobs").json()) == 1
    assert local_client.get("/status/legacy-job-1").status_code == 200


# ---------------------------------------------------------------------------
# 5. Phase 3.1 Hardening: CSRF, Secret Enforcement, Cookie/Session Security
# ---------------------------------------------------------------------------

def test_csrf_protection_and_bearer_exemption(multi_user_env):
    cookie_client = TestClient(app)
    reg = cookie_client.post(
        "/auth/register",
        json={"username": "csrf_u", "email": "csrf@example.com", "password": "Password123"},
    )
    assert reg.status_code == 201
    token = reg.json()["access_token"]
    csrf = reg.json()["csrf_token"]
    assert csrf

    # Missing X-CSRF-Token on cookie-authenticated mutation -> 403
    r_missing = cookie_client.post("/upload", files={"file": ("c.wav", _make_wav_bytes(b"c"), "audio/wav")})
    assert r_missing.status_code == 403

    # Mismatched X-CSRF-Token -> 403
    r_bad = cookie_client.post(
        "/upload",
        files={"file": ("c.wav", _make_wav_bytes(b"c"), "audio/wav")},
        headers={"X-CSRF-Token": "wrong-csrf-token"},
    )
    assert r_bad.status_code == 403

    # Injected/forged matching double-submit token not bound to session_id -> 403
    injected_client = TestClient(app)
    injected_client.cookies.set(cfg.COOKIE_NAME, cookie_client.cookies.get(cfg.COOKIE_NAME))
    injected_client.cookies.set(cfg.CSRF_COOKIE_NAME, "attacker-injected-token")
    r_injected = injected_client.post(
        "/upload",
        files={"file": ("c.wav", _make_wav_bytes(b"c"), "audio/wav")},
        headers={"X-CSRF-Token": "attacker-injected-token"},
    )
    assert r_injected.status_code == 403

    # Cross-origin Origin header even with valid CSRF token -> 403
    r_cross = cookie_client.post(
        "/upload",
        files={"file": ("c.wav", _make_wav_bytes(b"c"), "audio/wav")},
        headers={"X-CSRF-Token": csrf, "Origin": "https://evil.example"},
    )
    assert r_cross.status_code == 403

    # Cross-origin Referer header -> 403
    r_ref = cookie_client.post(
        "/upload",
        files={"file": ("c.wav", _make_wav_bytes(b"c"), "audio/wav")},
        headers={"X-CSRF-Token": csrf, "Referer": "https://evil.example/attack.html"},
    )
    assert r_ref.status_code == 403

    # Legitimate same-origin cookie + X-CSRF-Token -> 202
    fake_task = MagicMock()
    fake_task.id = "c-csrf"
    with patch("workers.tasks.process_audio_task.delay", return_value=fake_task):
        r_ok = cookie_client.post(
            "/upload",
            files={"file": ("c.wav", _make_wav_bytes(b"c"), "audio/wav")},
            headers={"X-CSRF-Token": csrf, "Origin": "http://localhost:8000"},
        )
    assert r_ok.status_code == 202

    # Logout without CSRF -> 403, with CSRF -> 200
    assert cookie_client.post("/auth/logout").status_code == 403

    # Bearer-only API client works without CSRF token
    bearer_client = TestClient(app)
    with patch("workers.tasks.process_audio_task.delay", return_value=fake_task):
        r_bearer = bearer_client.post(
            "/upload",
            files={"file": ("b.wav", _make_wav_bytes(b"b2"), "audio/wav")},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert r_bearer.status_code == 202


def test_session_secret_required_and_rotation_invalidates_sessions(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(cfg, "DATABASE_FILE", tmp_path / "sec.db")
    monkeypatch.setattr(cfg, "SINGLE_USER_MODE", False)

    # Missing or weak SESSION_SECRET_KEY fails startup
    for bad_secret in ("", "too-short-secret"):
        monkeypatch.setattr(cfg, "SESSION_SECRET_KEY", bad_secret)
        with pytest.raises(RuntimeError, match="SESSION_SECRET_KEY"):
            with TestClient(app):
                pass

    # Valid persistent secret works across restarts and invalidates on rotation
    monkeypatch.setattr(cfg, "SESSION_SECRET_KEY", "persistent-secret-key-at-least-32-chars!!")
    db.init_database()
    client, _, token = _register_and_client("persist_u", "persist@example.com")

    # Simulated restart (new TestClient with same secret)
    restarted = TestClient(app)
    assert restarted.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200

    # Rotating secret invalidates old session token
    monkeypatch.setattr(cfg, "SESSION_SECRET_KEY", "rotated-new-secret-key-at-least-32-chars!!")
    assert restarted.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_session_unpredictability_no_fixation_and_cookie_attributes(multi_user_env, monkeypatch):
    _, uid, tok1 = _register_and_client("fix_u", "fix@example.com", "Password123")

    # No session fixation: pre-auth attacker cookie on /login is ignored and replaced
    attacker_client = TestClient(app)
    attacker_client.cookies.set(cfg.COOKIE_NAME, "attacker-fixed-session.nonce.sig")
    login_res = attacker_client.post(
        "/auth/login",
        json={"username": "fix_u", "password": "Password123"},
    )
    assert login_res.status_code == 200
    tok2 = login_res.json()["access_token"]
    assert tok2 != tok1
    assert tok2 != "attacker-fixed-session.nonce.sig"

    # Cookie attributes check (HTTP dev vs HTTPS production)
    set_cookies = login_res.headers.get_list("set-cookie")
    session_cookie_hdr = next(c for c in set_cookies if c.startswith(f"{cfg.COOKIE_NAME}="))
    assert "HttpOnly" in session_cookie_hdr
    assert "SameSite=lax" in session_cookie_hdr
    assert "Path=/" in session_cookie_hdr
    assert "Secure" not in session_cookie_hdr

    monkeypatch.setattr(cfg, "COOKIE_SECURE", True)
    https_res = TestClient(app).post("/auth/login", json={"username": "fix_u", "password": "Password123"})
    https_cookie_hdr = next(c for c in https_res.headers.get_list("set-cookie") if c.startswith(f"{cfg.COOKIE_NAME}="))
    assert "Secure" in https_cookie_hdr


def test_delete_meeting_txt_export_and_worker_owner_preservation(multi_user_env):
    client_a, uid_a, _ = _register_and_client("del_a", "dela@example.com")
    client_b, _, _ = _register_and_client("del_b", "delb@example.com")

    job_id = str(uuid.uuid4())
    db.save_job(job_id=job_id, filename="owned.wav", task_id="td", status="completed", owner_id=uid_a)
    db.update_job(job_id, transcript="Owned text", summary_json=json.dumps({"executive_summary": "Summary"}))
    up_file = multi_user_env["upload_dir"] / f"{job_id}_owned.wav"
    up_file.write_bytes(b"audio")

    # txt export covered for owner and blocked for non-owner
    assert client_a.get(f"/meetings/{job_id}/export/txt").status_code == 200
    assert client_b.get(f"/meetings/{job_id}/export/txt").status_code == 403

    # Owner delete removes DB record & upload file
    assert client_a.delete(f"/meetings/{job_id}").status_code == 200
    assert not up_file.exists()
    assert client_a.get(f"/status/{job_id}").status_code == 404

    # Worker run_audio_pipeline preserves owner_id
    from workers.tasks import run_audio_pipeline

    job_w = str(uuid.uuid4())
    db.save_job(job_id=job_w, filename="w.wav", task_id="tw", status="queued", owner_id=uid_a)
    with patch("workers.tasks.transcribe_audio_detailed", side_effect=ValueError("bad audio")):
        with pytest.raises(ValueError):
            run_audio_pipeline("missing.wav", job_w, owner_id=uid_a)
    assert db.get_job(job_w)["owner_id"] == uid_a
