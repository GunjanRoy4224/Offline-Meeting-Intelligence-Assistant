# Security Architecture & Controls (`docs/SECURITY.md`)

This document describes the implemented security controls for **Offline Meeting Intelligence Assistant** (`feature/meeting-intelligence-upgrade`). It does not constitute a formal third-party security certification.

---

## 1. Authentication & Password Storage (`app/auth.py`)
- **Password Hashing:** Uses **Argon2id** (`argon2-cffi` `PasswordHasher`). Plaintext passwords are never stored or logged.
- **Credentials & Registration Validation (`app/models.py`):** `RegisterRequest` enforces `username` (`3–32` chars, `^[a-zA-Z0-9_.-]+$`), valid `email`, password length `8–128` with letter + digit, and `ConfigDict(extra="forbid")`.
- **Brute-Force Protection:** Failed logins increment `users.failed_login_attempts` in SQLite. Reaching `LOGIN_MAX_ATTEMPTS` (default `5`) locks the account for `LOGIN_LOCKOUT_MINUTES` (default `15`) and returns `HTTP 429`. Invalid credentials return generic `HTTP 401` to prevent username enumeration.

## 2. Session Management & Secret Handling (`app/auth.py`, `app/config.py`)
- **Session Tokens:** Issued as `{session_id}.{nonce}.{hmac_sha256_sig}` signed with `SESSION_SECRET_KEY`.
- **Server-Side Revocation:** SQLite `sessions` stores `SHA-256(token)` (`token_hash`), `expires_at`, and `revoked`. `POST /auth/logout` revokes the session server-side and clears cookies.
- **Persistent Secret Requirement:** When `SINGLE_USER_MODE=False`, `validate_security_config()` fails FastAPI startup (`RuntimeError`) if `SESSION_SECRET_KEY` is missing or shorter than `32` characters.
- **Cookie Attributes:** Session cookie (`omia_session`) sets `HttpOnly=True`, `SameSite="lax"`, `Path="/"`, and `Secure=COOKIE_SECURE` (`True` recommended behind HTTPS).

## 3. CSRF Protection (`app/auth.py`)
- **Session-Bound Double-Submit + Origin Validation:** Cookie-authenticated mutations (`POST`, `PUT`, `PATCH`, `DELETE`) require:
  1. `Origin` / `Referer` validation against `Host` and `CORS_ORIGINS`.
  2. `X-CSRF-Token` header matching `omia_csrf` cookie via `hmac.compare_digest`.
  3. Cryptographic HMAC-SHA256 verification binding the CSRF token to the active `session_id` (`csrf:{session_id}:{nonce}`), preventing unauthenticated cookie-injection or cross-session token reuse.
- **Bearer API Exemption:** Requests authenticated exclusively via `Authorization: Bearer <token>` do not require CSRF cookies/headers.

## 4. Authorization & Data Isolation (`app/db.py`, `app/main.py`)
- **Meeting Ownership (`owner_id`):** Every job stores `owner_id` from the authenticated session (client-supplied `owner_id` is ignored).
- **Query-Level Isolation:** `get_job`, `list_jobs`, `find_existing_job_by_hash`, `delete_job`, and `search_transcript_fts` (`JOIN jobs`) filter by `owner_id`. Non-owners receive `HTTP 403` without leaking meeting contents.
- **Mass-Assignment & XSS Prevention:** Request models use `ConfigDict(extra="forbid")`; `app/static/index.html` escapes dynamic strings via `escapeHtml()`.

## 5. Rate Limiting & Upload Controls (`app/rate_limit.py`, `app/audio_validation.py`)
- **Sliding-Window Limits:** Applied to `/auth/register` (`5/60s/IP`), `/auth/login` (`10/60s/IP`), `/upload` (`10/60s/user`), and `/meetings/{job_id}/ask` (`20/60s/user`).
- **Resource Caps:** `MAX_ACTIVE_JOBS_PER_USER=5`, `MAX_UPLOAD_SIZE=100 MB` (streamed with magic-byte verification), and `MAX_JSON_BODY_BYTES=1 MB` (`HTTP 413`).
- **Known Limitation:** `SlidingWindowRateLimiter` is in-memory per API process; multi-worker deployments (`API_WORKERS > 1`) should place shared Redis-backed or reverse-proxy rate limiting in front of FastAPI.
