# Phase 3 — Multi-User Security Report

**Project:** Offline Meeting Intelligence Assistant  
**Repository:** `https://github.com/GunjanRoy4224/Offline-Meeting-Intelligence-Assistant`  
**Working Directory:** `D:\proj\DS Projects\Offline-Meeting-Intelligence-Assistant-upgrade`  
**Branch:** `feature/meeting-intelligence-upgrade`  
**Date:** 2026-12-06  

---

## 1. Architecture & Authentication Design

- **Password Hashing (`app/auth.py`):** Uses **Argon2id** via `argon2-cffi` (`PasswordHasher`). Plaintext passwords are never stored or logged.
- **Session Tokens & Cookies (`app/auth.py`):**
  - Tokens are formatted as `{session_id}.{nonce}.{hmac_sha256_sig}` signed with `SESSION_SECRET_KEY` (or an ephemeral CSPRNG secret in dev if unset).
  - Server-side session records store only `SHA-256(token)` (`token_hash`), `expires_at`, and `revoked` in SQLite `sessions`.
  - Delivered via `HttpOnly`, `SameSite=Lax`, `Path=/` cookies (`Secure=COOKIE_SECURE`) and `Authorization: Bearer <token>`.
- **Brute-Force Protection:** Tracks `failed_login_attempts` and `locked_until` per user in SQLite; after `LOGIN_MAX_ATTEMPTS` (default `5`), locks login for `LOGIN_LOCKOUT_MINUTES` (default `15`) and returns `HTTP 429`. Returns generic `401 Invalid username or password` to prevent username enumeration.
- **Single-User Mode (`SINGLE_USER_MODE=True`):** Explicit configuration option for local single-user workflows without login prompts, mapping requests to `LOCAL_DEFAULT_USER_ID` (`local-single-user`). Default is `SINGLE_USER_MODE=False` (secure multi-user mode).

---

## 2. Database & Migration Changes (`app/db.py`)

- **New `users` table:** `user_id` (PK), `username` (UNIQUE), `email` (UNIQUE), `password_hash`, `is_active`, `failed_login_attempts`, `locked_until`, `created_at`, `updated_at` + indexes on `username` and `email`.
- **New `sessions` table:** `session_id` (PK), `user_id` (FK `ON DELETE CASCADE`), `token_hash` (UNIQUE), `expires_at`, `revoked`, `created_at` + indexes on `token_hash` and `user_id`.
- **`jobs` table migration:** Added `owner_id TEXT` via `ALTER TABLE`, created `idx_jobs_owner_id` and `idx_jobs_owner_created`, and backfilled any pre-existing unowned records (`owner_id IS NULL`) to `local-single-user` without deleting or overwriting existing meetings.
- **Query-Level Isolation:** `get_job`, `list_jobs`, `find_existing_job_by_hash`, `delete_job`, and `search_transcript_fts` (via `JOIN jobs`) enforce `owner_id` filtering at the SQL level.

---

## 3. Endpoint Authorization Matrix

| Endpoint | Auth Required | Ownership / Isolation | Rate / Abuse Controls |
| --- | --- | --- | --- |
| `GET /health` | Public | Returns service health only (no user data) | — |
| `GET /`, `/static/*` | Public | Static offline UI shell | — |
| `POST /auth/register` | Public | Creates user + session (`extra="forbid"`) | `RATE_LIMIT_REGISTER` (5/60s/IP) |
| `POST /auth/login` | Public | Verifies Argon2id + lockout (`extra="forbid"`) | `RATE_LIMIT_LOGIN` (10/60s/IP) + account lockout |
| `POST /auth/logout` | Optional | Revokes presented session token & clears cookie | — |
| `GET /auth/me` | Required (`401`) | Returns authenticated user profile | — |
| `POST /upload` | Required (`401`) | Sets `owner_id` from session; owner-scoped SHA-256 dedup | `RATE_LIMIT_UPLOAD` (10/60s/user), `MAX_ACTIVE_JOBS_PER_USER` (5), `MAX_UPLOAD_SIZE` (100 MB) |
| `GET /jobs` | Required (`401`) | Filtered by `owner_id` in SQLite | `limit` clamped `1..100` |
| `GET /status/{job_id}` | Required (`401`) | `_get_owned_job`: `404` missing, `403` non-owner | — |
| `POST /meetings/{job_id}/ask` | Required (`401`) | `_get_owned_job` + FTS5 `JOIN jobs` `owner_id` filter | `RATE_LIMIT_ASK` (20/60s/user), `extra="forbid"` |
| `PUT /meetings/{job_id}/review` | Required (`401`) | `_get_owned_job` + typed schemas (`extra="forbid"`) | `MAX_JSON_BODY_BYTES` (1 MB) |
| `GET /meetings/{job_id}/export/{fmt}` | Required (`401`) | `_get_owned_job` (`pdf`, `md`, `txt`, `csv`, `json`) | — |
| `DELETE /meetings/{job_id}` | Required (`401`) | `_get_owned_job` + deletes job, FTS5, and upload file | — |

---

## 4. Rate-Limiting & Input Hardening (`app/rate_limit.py`, `app/models.py`, `app/main.py`)

- Sliding-window rate limiter (`SlidingWindowRateLimiter`) applied to `/auth/register`, `/auth/login`, `/upload`, and `/meetings/{job_id}/ask`.
- `enforce_request_size_limit` HTTP middleware rejects non-multipart requests exceeding `MAX_JSON_BODY_BYTES` (`1 MB`) with `HTTP 413`.
- Mass-assignment protection via `ConfigDict(extra="forbid")` on `RegisterRequest`, `LoginRequest`, `ReviewUpdateRequest`, and `AskQuestionRequest`.

---

## 5. Security Test Results

All tests executed with real Argon2id hashing, real SQLite, and two separate user accounts (`user_a`, `user_b`) in `tests/test_phase3_security.py`, alongside the full existing suite:

```powershell
.\.venv\Scripts\python.exe -m pytest -v tests/
```

- **Phase 3 Security Tests (`tests/test_phase3_security.py`):** 8/8 passed
  - `test_unauthenticated_api_access_rejected`
  - `test_argon2id_hashing_and_login_logout_expired_sessions`
  - `test_login_brute_force_protection`
  - `test_cross_user_isolation_status_exports_qa_review_delete`
  - `test_cross_user_upload_dedup_isolation_and_spoofed_meeting_id`
  - `test_mass_assignment_rejected`
  - `test_rate_limiting_concurrency_and_request_size`
  - `test_legacy_migration_preserves_records_and_single_user_mode`
- **Full Suite:** **`57 passed`** (`0 failed`, `0 skipped`, `0 errors`).

---

## 6. Remaining Vulnerabilities & Deployment Limitations

1. **In-Memory Rate Limiter Scope:** `SlidingWindowRateLimiter` stores counters per worker process; multi-worker deployments (`API_WORKERS > 1`) should use a shared Redis-backed rate limiter or reverse-proxy limits (e.g., Nginx/Traefik).
2. **TLS & Cookie Security:** Local HTTP development uses `COOKIE_SECURE=False`; production multi-user deployments must terminate TLS (HTTPS) and set `COOKIE_SECURE=True` and a persistent `SESSION_SECRET_KEY`.
3. **Ephemeral Dev Secret:** If `SESSION_SECRET_KEY` is left unset, a per-process secret is generated at startup, invalidating existing sessions on server restart.
4. **Live Redis/Celery Blocker (from Phase 2A):** Docker Desktop daemon was not running on this host, so worker `owner_id` propagation was verified in code and unit/API tests rather than against a live Redis/Celery daemon.
