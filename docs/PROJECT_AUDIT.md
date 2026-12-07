# Project Audit Report — Offline Meeting Intelligence Assistant

**Repository:** `https://github.com/GunjanRoy4224/Offline-Meeting-Intelligence-Assistant.git`  
**Audit Clone Path:** `D:\proj\DS Projects\Offline-Meeting-Intelligence-Assistant-upgrade`  
**Branch:** `feature/meeting-intelligence-upgrade` (branched from `main` at `71361a9`)  
**Original Repo Status:** `D:\proj\DS Projects\Offline-Meeting-Intelligence-Assistant` untouched on `main` (`53278b3`)

---

## 1. Repository Integrity & Baseline Findings
- **Git Integrity:** `git fsck --full` passed with zero errors; clean working tree (`git status -s` empty).
- **Secrets / Credentials:** No `.env` or credentials committed; `.gitignore` properly excludes `.env`, `*.db`, `uploads/`, `.venv/`.
- **Baseline Test Suite:** `pytest -v tests/` $\rightarrow$ **9/9 passed in 1.07s** (`tests/test_validation.py` only; 0 API, worker, Whisper, or Ollama tests).
- **Baseline Service Connectivity:**
  - **FastAPI `/health`:** `200 OK` via `TestClient(app)`.
  - **Ollama:** `200 OK` on `http://localhost:11434/api/tags`; installed model is **`qwen3.5:4b`** (3.3 GB), whereas `app/config.py` defaults to `qwen2.5:latest` (not installed).
  - **Redis / Docker:** Redis unavailable on `127.0.0.1:6379` (Docker Desktop daemon not running; no native `redis-server` binary on Windows).

---

## 2. Current Architecture
```text
Browser / Client (app/static/index.html)
  └─► POST /upload (FastAPI, app/main.py)
        ├─► Save file to uploads/{job_id}_{filename}
        ├─► Insert SQLite row (database/jobs.db)
        └─► process_audio_task.delay() ──► Redis (6379) ──► Celery Worker (workers/tasks.py)
                                                              ├─► Faster-Whisper (whisper_processor.py)
                                                              ├─► Ollama Qwen (ollama_processor.py)
                                                              ├─► Pydantic v2 (validation.py)
                                                              └─► Update SQLite + delete upload
```

---

## 3. Prioritized Issues Found

### Critical
1. **Silent Queue Failure Leaves Jobs Stuck Forever (`app/main.py` — `upload_audio`)**
   - **What is wrong:** When `process_audio_task.delay(...)` raises an exception (e.g., Redis down), `upload_audio` logs a warning, sets `task_id="local"`, and still returns **HTTP 202 `status="queued"`**.
   - **Why it matters:** The job is never processed and stays `queued` indefinitely while the uploaded audio file remains orphaned on disk.
   - **Fix:** Return HTTP `503` (or mark job `failed`, clean up the uploaded file, and return an error—or support explicit local fallback mode if configured) when Celery/Redis dispatch fails.
   - **Test:** Mock `process_audio_task.delay` failure in API tests; verify HTTP `503`, `status="failed"`, and temp file cleanup.

2. **Stored XSS via Unescaped `innerHTML` (`app/static/index.html` — `fetchJobs`, `startPolling`, `openModal`)**
   - **What is wrong:** `job.filename`, `job.status`, `data.progress`, `data.transcript`, `t.assignee`, `t.deadline`, `t.task`, and `data.error` are interpolated directly into `innerHTML`.
   - **Why it matters:** Malicious filenames or prompt-injected LLM outputs can execute arbitrary JavaScript in the user's browser.
   - **Fix:** Replace `innerHTML` interpolation of untrusted strings with `textContent` / DOM element builders (`createElement`) or strict HTML escaping (`escapeHtml()`).
   - **Test:** Verify `<script>` / `<img onerror=...>` payloads in filename/transcript/task render as literal text.

### High
3. **Browser `MediaRecorder` Format Mismatch (`app/static/index.html` — `recordBtn` handler)**
   - **What is wrong:** `MediaRecorder` output is wrapped in `new Blob(audioChunks, { type: 'audio/wav' })` and named `.wav`, even though browsers produce `audio/webm` (Opus) or `audio/ogg`.
   - **Why it matters:** Lies about container/codec format and fails strict content-header validation.
   - **Fix:** Use `mediaRecorder.mimeType` (e.g. `audio/webm` / `audio/ogg`), use matching `.webm`/`.ogg` extension, and add `audio/webm` to `ALLOWED_AUDIO_FORMATS`.
   - **Test:** Upload valid WebM/Opus audio and verify validation & decoding succeed.

4. **MIME-Only Upload Validation & Empty File Acceptance (`app/main.py` — `validate_audio_file`, `save_upload_file`)**
   - **What is wrong:** `validate_audio_file` trusts `file.content_type` alone, ignores file extension and magic bytes/container headers, and accepts `0`-byte files.
   - **Why it matters:** Arbitrary non-audio files (or empty files) can be queued with a spoofed `Content-Type`.
   - **Fix:** Validate extension, non-empty size (`written > 0`), and magic-byte/header signatures (`RIFF/WAVE`, `ID3`/`\xff\xfb`, `OggS`, `fLaC`, `ftyp` for M4A, `0x1A45DFA3` for WebM).
   - **Test:** Upload empty, `.txt` spoofed as `audio/wav`, and corrupted files; verify HTTP `400` and cleanup.

5. **SQLite Connection Leaks, Missing WAL/Busy Timeout & Indexes (`app/main.py`, `workers/tasks.py`)**
   - **What is wrong:** Raw `sqlite3.connect()` calls without `with` context managers or `try/finally`, no `PRAGMA journal_mode=WAL`, no `busy_timeout`, and no index on `created_at`.
   - **Why it matters:** Concurrent API reads and Celery worker writes risk `database is locked` errors or leaked file handles on exceptions.
   - **Fix:** Centralize SQLite connection helper with `timeout=30.0`, `WAL`, `foreign_keys=ON`, `try/finally` close, and proper indexes.
   - **Test:** Concurrent DB read/write tests under `tests/test_storage.py`.

6. **Unbounded `asyncio.gather()` & Repeated `httpx.AsyncClient` / No Sentence Boundaries (`workers/processors/ollama_processor.py`)**
   - **What is wrong:** All transcript chunks are fired simultaneously with `asyncio.gather()`, creating a new `httpx.AsyncClient` on every chunk, using character slicing (`2000` chars) that cuts mid-sentence/mid-word, and silently ignoring failed chunks without surfacing partial extraction status.
   - **Why it matters:** Overwhelms local Ollama/VRAM on long meetings, drops tasks on partial timeouts without warning, and loses sentence context.
   - **Fix:** Bound concurrency with `asyncio.Semaphore` (configurable, default `2`), reuse a single `httpx.AsyncClient`, implement sentence-aware chunking with position/timestamp metadata, and track/report chunk failures transparently.
   - **Test:** Mock multi-chunk extraction with partial chunk failure and verify bounded concurrency + partial-failure metadata.

### Medium
7. **Celery Retry State Visibility & Idempotency (`workers/tasks.py`)**
   - **What is wrong:** On transient `Exception`, `process_audio_task` calls `self.retry(...)` without updating `progress` to `retrying` (or distinguishing retry vs. permanent failure), and leaves `uploads/` file behind if all retries fail.
   - **Fix:** Track retry attempt (`retrying (attempt X/3)`), only mark `status="failed"` when retries are exhausted (or non-retryable error), clean up temp audio on permanent failure (configurable retention), and skip duplicate processing if job is already `completed`.
8. **Whisper Flattens Segments & Hardcodes English (`workers/processors/whisper_processor.py`)**
   - **What is wrong:** `language="en"` is hardcoded (blocking multilingual detection/transcription), and timestamped segments (`start`, `end`, `text`) are discarded into a single flat string.
   - **Fix:** Preserve timestamped `segments` JSON, support `language=None` (auto-detect) or explicit language code, and record detected language + stage timings.
9. **Insecure CORS Default (`app/main.py`)**
   - **What is wrong:** `allow_origins=["*"]` with `allow_credentials=True` on a local-first privacy app.
   - **Fix:** Default `CORS_ORIGINS` to `http://localhost:8000,http://127.0.0.1:8000` (configurable via env).
10. **Generic Frontend Upload Errors & Missing `retrying` State (`app/static/index.html`)**
    - **Fix:** Parse and display server `detail` error messages, handle `retrying` / `queued` / `failed` states cleanly, and stop polling cleanly on `completed` or `failed`.

### Low
11. **Missing `docs/` & `app/config.py` Model Mismatch:** `OLLAMA_MODEL` defaults to `qwen2.5:latest`, whereas local Ollama has `qwen3.5:4b`. Documented in `.env.example` and configurable via env.
12. **README Overclaims & Missing Test Coverage:** Only 9 validation unit tests exist; no API, storage, Whisper, or Ollama integration tests.

---

## 4. Prioritized Improvement Plan
- **Phase 1:** Fix Critical/High/Medium issues above, add `tests/test_api.py` and `tests/test_storage.py`, run smoke & regression tests, and write `docs/PHASE_1_REPAIR_REPORT.md`.
- **Phase 2:** Add Automatic Meeting Summary, Structured Meeting Minutes, Evidence-Backed Decisions/Tasks, Ask This Meeting (SQLite FTS5 + Ollama), Review/Edit endpoints + UI, and PDF/Markdown/CSV/JSON Exports.
- **Phase 3:** Add Multilingual transcription (Whisper auto-detect + manual override), multilingual summaries/minutes, and multilingual Q&A.
- **Phase 4:** Run full functional, quality, and end-to-end benchmark suite (`docs/TEST_REPORT.md`, `docs/PERFORMANCE_BENCHMARK.md`, `docs/QUALITY_EVALUATION.md`) and update `README.md`.
