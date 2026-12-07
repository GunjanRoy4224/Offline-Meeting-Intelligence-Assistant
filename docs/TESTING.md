# Testing & Verification Guide — Offline Meeting Intelligence Assistant

**Branch:** `feature/meeting-intelligence-upgrade`  
**Test Command:** `.\.venv\Scripts\python.exe -m pytest -v tests/`  
**Latest Verified Result:** **61 / 61 passed** (`32.80s`)

---

## 1. Automated Test Suite Breakdown

| Test File | Cases | Covered Scope | Result |
| --- | ---: | --- | --- |
| `tests/test_api.py` | 7 | `/health`, empty upload rejection, spoofed MIME/magic-byte rejection, unsupported extension, `503` + `failed` + cleanup when Redis/Celery down, duplicate SHA-256 deduplication, `404` on missing job | **7/7 PASSED** |
| `tests/test_intelligence_and_exports.py` | 4 | `<think>` tag stripping + JSON extraction, sentence-aware timestamped chunking, `/review` user-edit preservation without altering transcript, PDF/MD/CSV/JSON exports, `/ask` grounded Q&A | **4/4 PASSED** |
| `tests/test_phase2a_repairs.py` | 15 | Fail-fast vs. transient Celery retry behavior, Beat `cleanup_old_uploads` schedule & active-job protection, startup stale-job recovery, `/health` degraded/unavailable checks, `X-Meeting-ID`, `ReviewUpdateRequest` validation, `.env.example` & `README.md` sync | **15/15 PASSED** |
| `tests/test_phase2b_offline_and_pdf.py` | 11 | Zero external CDN/font URLs in `index.html`, local `app.css`/`icons.css` serving & icon class coverage, English/Hindi/mixed/long/edge-case Unicode PDF generation | **11/11 PASSED** |
| `tests/test_phase3_security.py` | 12 | Auth enforcement, Argon2id hashing, login/logout/expired sessions, brute-force lockout (`429`), cross-user `403` isolation, `owner_id`-scoped dedup, mass-assignment rejection, rate limits, legacy migration, session-bound CSRF + Bearer exemption, secret rotation, cookie attributes | **12/12 PASSED** |
| `tests/test_storage.py` | 3 | SQLite WAL `save_job`/`get_job`/`update_job`, 5-thread concurrent updates, FTS5 strict per-meeting isolation | **3/3 PASSED** |
| `tests/test_validation.py` | 9 | Pydantic v2 `TaskSchema` validation, deadlines, confidence bounds, batch filtering | **9/9 PASSED** |

---

## 2. Live Integration & Browser Verification
- **Live Stack:** Verified against Docker Redis (`audio_pipeline_redis`), Celery Worker (`--pool=solo`), Celery Beat, FastAPI (`/health` `200 ok`), Faster-Whisper (`base`, `int8` CPU), and local Ollama (`qwen3.5:4b`).
- **End-to-End Browser Flow (Headless Chrome + Playwright):** Registered user, uploaded spoken WAV, waited for `100% Completed`, inspected Summary/Transcript/Q&A/Export tabs, and logged out with `EXTERNAL_REQUESTS: []` and `PAGE_ERRORS: []`.
- **Pipeline Benchmark:** Verified via `scripts/benchmark_e2e.py` (see [docs/PERFORMANCE.md](PERFORMANCE.md)).
