# Phase 2A — P1 Reliability & Health Repairs Report

**Project:** Offline Meeting Intelligence Assistant  
**Repository:** `https://github.com/GunjanRoy4224/Offline-Meeting-Intelligence-Assistant`  
**Working Directory:** `D:\proj\DS Projects\Offline-Meeting-Intelligence-Assistant-upgrade`  
**Branch:** `feature/meeting-intelligence-upgrade`  

---

## 1. Summary of Changes Made

### 1.1 Celery Retry Configuration (`workers/celery_app.py`, `workers/tasks.py`)
- Removed the conflicting global `task_autoretry_for=(Exception,)` and `task_max_retries=3` from `celery_app.conf.update(...)` in `workers/celery_app.py`.
- Preserved explicit task-level retry handling in `workers/tasks.py` (`process_audio_task`):
  - Non-retryable input errors (`FileNotFoundError`, `ValueError`) fail immediately, mark the job as `failed`, clean up temporary audio (unless `RETAIN_AUDIO_ON_FAILURE=True`), and re-raise without calling `self.retry(...)`.
  - Transient exceptions transition the job to `retrying` (up to `max_retries=3`) and invoke `self.retry(exc=exc, countdown=60)`.

### 1.2 Automatic Upload Cleanup (`workers/celery_app.py`, `workers/tasks.py`, `app/db.py`)
- Added `workers.tasks.cleanup_old_uploads` to `task_routes` (`"audio_processing"` queue) and configured Celery Beat in `workers/celery_app.py`:
  - `"cleanup-old-uploads-daily"` running via `crontab(hour=3, minute=0)` with `kwargs={"days": 7}`.
- Added `get_active_job_ids()` in `app/db.py` returning `job_id`s with `status IN ('queued', 'processing', 'retrying')`.
- Updated `cleanup_old_uploads(days=7)` in `workers/tasks.py` to skip any file whose filename begins with `{active_job_id}_`, catch and log per-file `OSError`/deletion errors safely, and return `{"deleted_count": ..., "skipped_active": ..., "errors": ...}`.

### 1.3 Stale-Job Recovery (`app/config.py`, `app/db.py`, `app/main.py`)
- Added `STALE_JOB_MINUTES = int(os.getenv("STALE_JOB_MINUTES", 30))` to `app/config.py`.
- Added `updated_at` column to `jobs` (`_EXTRA_COLUMNS` in `app/db.py`) and populated `updated_at` in `save_job()` and `update_job()`.
- Added `recover_stale_jobs(stale_minutes: int = 30) -> int` in `app/db.py`:
  - Marks orphaned `processing` and `retrying` jobs whose `updated_at` (or `created_at` fallback) exceeds `stale_minutes` as `failed` with `progress="failed (stale recovery)"` and an explanatory `error`.
  - Leaves recently active jobs (`age_seconds < stale_minutes * 60`) and `queued`/`completed`/`failed` jobs untouched.
  - Idempotent across repeated executions.
- Hooked `recover_stale_jobs(STALE_JOB_MINUTES)` into FastAPI `lifespan` startup in `app/main.py`.

### 1.4 Real Health Checks (`app/main.py`)
- Replaced the static `/health` response with real dependency probes:
  - `_check_sqlite()`: executes `SELECT 1` via `get_connection()`.
  - `_check_redis()`: pings `REDIS_URL` with 1.5s connect/socket timeout.
  - `_check_celery(redis_ok)`: inspects active Celery workers via `celery_app.control.inspect(timeout=1.0).ping()` when Redis is reachable.
  - `_check_ollama()`: async `GET {OLLAMA_HOST}/api/tags` via `httpx.AsyncClient(timeout=2.0)`.
- Status and HTTP code mapping:
  - `200 OK` with `status: "ok"` when SQLite, Redis, Celery, and Ollama all report `"ok"`.
  - `200 OK` with `status: "degraded"` when SQLite is `"ok"` and one or more of Redis, Celery, or Ollama is `"degraded"` or `"unavailable"`.
  - `503 Service Unavailable` with `status: "unavailable"` when SQLite is `"unavailable"`.

### 1.5 Environment Configuration Synchronization (`.env.example`)
- Synchronized `.env.example` with `app/config.py` defaults:
  - `WHISPER_LANGUAGE=auto`
  - `OLLAMA_MODEL=qwen3.5:4b`
  - `OLLAMA_MAX_CONCURRENCY=2`
  - `API_HOST=127.0.0.1`
  - `CORS_ORIGINS=http://localhost:8000,http://127.0.0.1:8000`
  - `ALLOW_LOCAL_SYNC_FALLBACK=False`
  - `RETAIN_AUDIO_ON_FAILURE=False`
  - `STALE_JOB_MINUTES=30`
  - `CONFIDENCE_THRESHOLD=0.5`

### 1.6 `X-Meeting-ID` Header Propagation (`app/db.py`, `app/models.py`, `app/main.py`)
- Added `meeting_id` column and `idx_jobs_meeting_id` index in `app/db.py`.
- Updated `save_job()`, `update_job()`, and `list_jobs(limit=20, meeting_id=None)` to store and filter by `meeting_id`.
- Added `meeting_id: Optional[str] = None` to `UploadResponse` and `StatusResponse` in `app/models.py`.
- Updated `POST /upload` in `app/main.py` to accept `X-Meeting-ID` header (matching `data/recorder.py`) or `meeting_id` form field, store it in SQLite, and return it in `UploadResponse`, `GET /status/{job_id}`, and `GET /jobs?meeting_id=...`.

### 1.7 `ReviewUpdateRequest` Schema Validation (`app/models.py`, `app/main.py`)
- Tightened `Decision` in `app/models.py` with a non-empty `decision` validator and `status: Literal["pending_review", "approved", "rejected"]`.
- Added `SummaryReviewSchema` and `MinutesReviewSchema` in `app/models.py`.
- Replaced raw `dict[str, Any]` fields in `ReviewUpdateRequest` with `SummaryReviewSchema`, `MinutesReviewSchema`, `list[Task]`, and `list[Decision]`.
- Updated `PUT /meetings/{job_id}/review` in `app/main.py` to serialize validated Pydantic models via `model_dump(...)`.

---

## 2. Files Modified / Created in Phase 2A

| File | Action | Purpose |
| --- | --- | --- |
| `app/config.py` | Modified | Added `STALE_JOB_MINUTES` setting |
| `app/db.py` | Modified | Added `meeting_id` & `updated_at` columns, `get_active_job_ids()`, `recover_stale_jobs()`, `meeting_id` filtering |
| `app/models.py` | Modified | Added `meeting_id` to response models; typed `ReviewUpdateRequest` with `Task`, `Decision`, `SummaryReviewSchema`, `MinutesReviewSchema` |
| `app/main.py` | Modified | Startup stale-job recovery, real `/health` checks, `X-Meeting-ID` propagation, typed review serialization |
| `workers/celery_app.py` | Modified | Removed `task_autoretry_for=(Exception,)` conflict; added Celery Beat `cleanup-old-uploads-daily` schedule |
| `workers/tasks.py` | Modified | Protected active job uploads in `cleanup_old_uploads()` and logged/returned deletion errors safely |
| `.env.example` | Modified | Synchronized defaults with `app/config.py` |
| `tests/test_api.py` | Modified | Updated `test_health_endpoint` for real dependency status (`ok` or `degraded` when Redis/Celery offline) |
| `tests/test_phase2a_repairs.py` | Created | 11 regression tests covering all Phase 2A fixes |
| `docs/PHASE_2A_REPAIR_REPORT.md` | Created | This Phase 2A repair report |

---

## 3. Tests Executed & Actual Results

Command executed:
```powershell
.\.venv\Scripts\python.exe -m pytest -v tests/
```

Result: **34 passed in 7.87s** (`0 failed`, `0 skipped`, `0 errors`):
- `tests/test_api.py`: 7 passed
- `tests/test_intelligence_and_exports.py`: 4 passed
- `tests/test_phase2a_repairs.py`: 11 passed
  - `test_celery_autoretry_conflict_removed`
  - `test_process_audio_task_fails_immediately_on_non_retryable[ValueError]`
  - `test_process_audio_task_fails_immediately_on_non_retryable[FileNotFoundError]`
  - `test_process_audio_task_retries_transient_error`
  - `test_celery_beat_schedules_cleanup_old_uploads`
  - `test_cleanup_old_uploads_protects_active_and_handles_errors`
  - `test_recover_stale_jobs_and_idempotency`
  - `test_health_check_ok_degraded_and_unavailable`
  - `test_x_meeting_id_propagation_and_filter`
  - `test_review_update_request_validation`
  - `test_env_example_matches_config_defaults`
- `tests/test_storage.py`: 3 passed
- `tests/test_validation.py`: 9 passed

---

## 4. Live Dependency & Redis/Celery Verification

Live FastAPI `/health` check executed against running local environment (`TestClient(app).get('/health')` without mocks):
- **HTTP Status:** `200`
- **Overall `status`:** `"degraded"`
- **SQLite:** `"ok"`
- **Ollama (`http://localhost:11434/api/tags`):** `"ok"` (`HTTP 200 OK`)
- **Redis (`redis://localhost:6379/0`):** `"unavailable"` (`Timeout connecting to server`)
- **Celery worker:** `"unavailable"` (`Redis unavailable`)

**Limitation:** Real Redis and a live Celery worker + Celery Beat daemon were not running on this machine during Phase 2A verification, so live end-to-end Celery broker enqueue/execution/beat scheduling could not be exercised against a live Redis instance. All Celery/Beat/cleanup/retry paths are verified via unit/regression tests and configuration inspection, while live `/health` accurately detects and reports Redis/Celery unavailability.

---

## 5. Remaining Audit Findings (Post-Phase 2A)

- **Live Redis + Celery Worker + Beat Execution:** Requires starting Redis and Celery worker/beat services to verify brokered task execution end-to-end.
- **Deferred P2/Optional Items (outside Phase 2A scope):** Any lower-priority UI/operational enhancements not included in Phase 2A remain untouched per strict scope boundaries.
