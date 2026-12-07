# Phase 2A — Live Integration Verification Report

**Project:** Offline Meeting Intelligence Assistant  
**Repository:** `https://github.com/GunjanRoy4224/Offline-Meeting-Intelligence-Assistant`  
**Working Directory:** `D:\proj\DS Projects\Offline-Meeting-Intelligence-Assistant-upgrade`  
**Branch:** `feature/meeting-intelligence-upgrade`  
**Verification Date:** 2026-12-06  

---

## 1. Service Availability & Blocker Summary

| Service / Component | Status During Verification | Details |
| --- | --- | --- |
| **Docker Desktop / Redis** | **Unavailable (Blocker)** | `docker info` and `docker compose up -d redis` failed (`open //./pipe/dockerDesktopLinuxEngine: The system cannot find the file specified.`). No native `redis-server` or `memurai` is installed; TCP `127.0.0.1:6379` is closed (`TcpTestSucceeded: False`). |
| **Celery Worker & Beat** | **Blocked on Redis** | Cannot connect to broker/backend (`redis://localhost:6379/0`) while Redis is unavailable. |
| **Ollama (`http://localhost:11434`)** | **Available (`ok`)** | Live `GET http://localhost:11434/api/tags` returned `HTTP/1.1 200 OK`. |
| **SQLite (`app/db.py`)** | **Available (`ok`)** | WAL + FTS5 database initialized and queried successfully. |
| **FastAPI App (`app/main.py`)** | **Available (`ok`)** | Verified directly via `TestClient(app)` against real SQLite and live Ollama. |

---

## 2. Verification Results by Area

### 2.1 Redis and Celery
**Command executed:**
```powershell
docker --version; docker info --format "{{.ServerVersion}}" 2>&1
Test-NetConnection -ComputerName 127.0.0.1 -Port 6379 | Select-Object TcpTestSucceeded
docker compose -f "D:\proj\DS Projects\Offline-Meeting-Intelligence-Assistant-upgrade\docker-compose.yml" up -d redis 2>&1
```
**Actual output:**
- `Docker version 29.1.3, build f52814d`
- `failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine: open //./pipe/dockerDesktopLinuxEngine: The system cannot find the file specified.`
- `TcpTestSucceeded: False`
- `unable to get image 'redis:7-alpine': error during connect: ... open //./pipe/dockerDesktopLinuxEngine: The system cannot find the file specified.`

**Status:** **Blocked (cannot start Redis/Docker on host).**  
Because Redis could not be started, live worker `celery inspect ping`, live brokered task lifecycle, live brokered transient retry, and live brokered `ValueError`/`FileNotFoundError` fail-fast execution could **not** be verified against a running Redis broker. (Unit/regression tests in `tests/test_phase2a_repairs.py` cover `process_audio_task` behavior with mocked `run_audio_pipeline`, which is **not** counted as live broker integration.)

**Observed live Redis-down `/upload` latency issue:**  
When `POST /upload` was executed without mocks while Redis was offline, `process_audio_task.delay(...)` triggered Celery/Kombu's default Redis retry loop (`Retry (0/20)` through `Retry (19/20)` in 1s+4s intervals), blocking the HTTP request for **~101 seconds** (`23:19:22` to `23:21:03`) before raising `Retry limit exceeded` and returning `HTTP 503`.

---

### 2.2 Celery Beat and Cleanup
**Controlled non-mocked verification executed (configuration + real filesystem + real SQLite):**
```powershell
.\.venv\Scripts\python.exe -c "... celery_app.conf.beat_schedule ... tasks_mod.cleanup_old_uploads(days=7)"
```
**Actual output:**
- `BEAT_SCHEDULE`: `{'cleanup-old-uploads-daily': {'task': 'workers.tasks.cleanup_old_uploads', 'schedule': <crontab: 0 3 * * * (m/h/dM/MY/d)>, 'kwargs': {'days': 7}}}`
- `TASK_AUTORETRY_FOR`: `None`
- `CLEANUP_RESULT`: `{'deleted_count': 2, 'skipped_active': 3, 'errors': []}`
- `REMAINING_FILES`: `['p1_p1.wav', 'q1_q1.wav', 'r1_r1.wav']`

**Verified:**
- `cleanup-old-uploads-daily` is registered in `celery_app.conf.beat_schedule`.
- Controlled execution against real temporary files (aged 10 days) and real SQLite deleted the `completed` job file and `orphan_old.wav` (`deleted_count: 2`) while preserving `queued` (`q1_q1.wav`), `processing` (`p1_p1.wav`), and `retrying` (`r1_r1.wav`) files (`skipped_active: 3`).
- **Blocked:** Live Beat daemon process startup, Beat lock/single-scheduler verification, and live Beat-to-worker task dispatch could not be run without Redis.

---

### 2.3 Stale-Job Recovery
**Controlled real-SQLite verification executed:**
- Created `recent-1` (`processing`, `updated_at` 3 min ago), `stale-proc` (`processing`, `updated_at` 45 min ago), and `stale-retry` (`retrying`, `updated_at` 45 min ago).
- Executed `db.recover_stale_jobs(30)` twice.

**Actual output:**
```text
STALE_RECOVERY_RUN1: 2 RUN2_IDEMPOTENT: 0
recent-1 -> processing | queued
stale-proc -> failed | failed (stale recovery)
stale-retry -> failed | failed (stale recovery)
```
**Verified:** Recent `processing` job remained untouched; both stale `processing` and `retrying` jobs transitioned to `failed`; second call returned `0` (idempotent).

---

### 2.4 Health Checks (`/health`)
**Unmocked probes executed via `TestClient(app)`:**

1. **Live environment (SQLite up, Ollama up, Redis down, Celery down):**
   - Status: `200`
   - Body: `{"status": "degraded", ..., "services": {"sqlite": {"status": "ok"}, "redis": {"status": "unavailable", "error": "Timeout connecting to server"}, "celery": {"status": "unavailable", "workers": [], "error": "Redis unavailable"}, "ollama": {"status": "ok"}}}`
2. **Ollama unreachable (`OLLAMA_HOST=http://127.0.0.1:19999`):**
   - Status: `200`
   - Body: `{"status": "degraded", ..., "services": {..., "ollama": {"status": "unavailable", "error": ""}}}`
   - *Observation:* `str(httpx.ConnectError)` was empty (`""`) on connection refusal; formatting errors as `f"{type(exc).__name__}: {exc}"` would make Ollama error diagnostics clearer.
3. **SQLite unavailable (`DATABASE_FILE` set to directory):**
   - Status: `503 Service Unavailable`
   - Body: `{"status": "unavailable", ..., "services": {"sqlite": {"status": "unavailable", "error": "unable to open database file"}, ...}}`
4. **All dependencies available & Celery-only unavailable (with Redis up):**
   - **Blocked on Redis** (cannot be tested live without a running Redis server).

**Liveness vs. Readiness Evaluation (No code changed):**
- Currently `/health` mixes liveness (process/API + SQLite) and readiness (Redis + Celery worker + Ollama) into a single endpoint returning `200` for both `"ok"` and `"degraded"`, and `503` only when SQLite is down.
- Separating **`/health/live`** (fast process + SQLite check returning `200`/`503`, never calling Redis/Celery/Ollama) from **`/health/ready`** (checking Redis, Celery workers, and Ollama, returning `503` when async processing dependencies are unavailable unless `ALLOW_LOCAL_SYNC_FALLBACK=true`) would give orchestrators/load balancers clearer semantics and avoid blocking liveness probes on 1–2s network/worker inspection timeouts.

---

### 2.5 Existing Functionality & Pytest Suite
**Live API verification (no mocks, real SQLite, Redis offline):**
- `POST /upload` with `X-Meeting-ID: live-mtg-01` → `503` (`{'detail': 'Background worker queue (Redis/Celery) is unavailable. Job marked failed.'}`)
- `GET /jobs?meeting_id=live-mtg-01` → `200`, returned `1` job with `meeting_id='live-mtg-01'`, `status='failed'`
- `PUT /meetings/{job_id}/review` (valid `Task` + `Decision`) → `200`
- `PUT /meetings/{job_id}/review` (empty `assignee`, `confidence: 2.0`) → `422 Unprocessable Content`

**Full Pytest Suite:**
```powershell
.\.venv\Scripts\python.exe -m pytest -v tests/
```
**Actual output:** **`34 passed in 15.42s`** (`0 failed`, `0 skipped`, `0 errors`).

---

### 2.6 README Documentation Audit (No edits made)
Inspected `README.md` (lines 1–76):
1. **Missing Celery Beat command:** `Local Setup & Execution` documents Redis (`docker compose up -d redis`), Ollama (`ollama serve`), Celery worker (`celery -A workers.celery_app worker --loglevel=info --pool=solo`), and FastAPI (`uvicorn app.main:app --host 127.0.0.1 --port 8000`), **but does not document how to start Celery Beat** (`celery -A workers.celery_app beat --loglevel=info`) for scheduled `cleanup_old_uploads`, nor does it warn that only a single Beat process should run.
2. **Missing `.env` initialization step:** `.env.example` exists, but `README.md` does not instruct users to copy `.env.example` to `.env` before starting.
3. **Outdated test count:** Line 74 still states `23/23 pytest tests passing` instead of `34/34`.
4. **Terminal count label:** Heading says `(5 Terminals)`, which will need updating if Celery Beat is added as a separate process.

---

## 3. Unresolved Issues & Blockers

1. **[Blocker] Docker Desktop / Redis not running on host:** Live Redis, live Celery worker (`inspect ping`), live brokered task lifecycle/retries, live Beat dispatch, and live `all-ok` / `celery-only-down` `/health` states remain unverified against real Redis/Celery.
2. **[Finding] `/upload` blocks ~101s when Redis is down:** Celery/Kombu's default result-backend/broker reconnect loop (`20` retries) stalls `POST /upload` for ~101s before returning `503`.
3. **[Finding] Empty `error` string on Ollama `ConnectError`:** `_check_ollama()` logs `str(exc)` which is `""` for `httpx.ConnectError`.
4. **[Docs] `README.md` gaps:** Missing Celery Beat startup command, missing `.env` setup instruction, and outdated `23/23` test count.
