# Offline Meeting Intelligence Assistant

A local-first, privacy-focused AI meeting intelligence platform that converts meeting audio into timestamped transcripts, executive summaries, structured meeting minutes, evidence-backed decisions, deduplicated action items, grounded Q&A (**Ask This Meeting**), and multilingual exports (**PDF, Markdown, CSV, JSON**).

With the default local configuration (`OLLAMA_HOST=http://localhost:11434`), all speech transcription (`Faster-Whisper`) and LLM inference (`Ollama` / `qwen3.5:4b`) run **locally** on your machine without sending meeting audio, transcripts, or prompts to external cloud APIs. Configuring a different `OLLAMA_HOST` endpoint changes that privacy boundary.

---

## Problem Statement

Teams and individuals handling sensitive meetings (engineering reviews, legal/compliance discussions, healthcare, internal planning) often avoid cloud transcription and summarization tools due to data residency, privacy, and cost constraints. Existing local scripts frequently lack multi-user isolation, reliable background queuing, structured minute/action extraction, grounded transcript search, and offline-bundled UI/PDF assets.

---

## Key Features

- **100% Offline Web UI:** Local CSS ([app.css](app/static/css/app.css)) and SVG-mask icons ([icons.css](app/static/css/icons.css)) served by FastAPI with zero external CDN requests.
- **Hardened Audio Upload & Recording:** Extension + MIME + magic-byte validation (`MP3`, `WAV`, `OGG`, `FLAC`, `M4A`, `WEBM`, max `100 MB`), empty-file rejection, owner-scoped SHA-256 deduplication, inline upload feedback, and native browser `MediaRecorder` capture.
- **Multilingual Transcription & Exports:** Automatic language detection or manual selection (`en`, `hi`, `es`, `fr`, `de`) via `Faster-Whisper`, configurable output language for summaries/minutes/Q&A, and bundled `Noto Sans` + `Noto Sans Devanagari` fonts (`app/assets/fonts/`, [OFL.txt](app/assets/fonts/OFL.txt)) for Latin and Hindi/Devanagari PDF exports.
- **Meeting Intelligence & Review:** Executive summaries, structured minutes, evidence-backed decisions, deduplicated action items, inline editing (`User-Edited` vs. `AI-Generated`), meeting search/delete, and **PDF / Markdown / CSV / JSON** downloads.
- **Ask This Meeting (Grounded Q&A):** SQLite FTS5 per-meeting and per-owner isolated retrieval + local Ollama Q&A with timestamped citations.
- **Multi-User Security & Single-User Mode:** Argon2id password hashing, SQLite `users` & `sessions`, session-bound HMAC CSRF protection + Origin/Referer checks, brute-force lockout, sliding-window rate limits, and an explicit `SINGLE_USER_MODE=True` toggle.
- **Background Reliability:** Bounded Redis publish retries (`<5s` HTTP `503` when Redis is offline), fail-fast on `ValueError`/`FileNotFoundError`, startup stale-job recovery (`STALE_JOB_MINUTES=30`), and Celery Beat `cleanup_old_uploads` protecting active jobs.

---

## Technology Stack

- **Backend API & Auth:** Python `3.11+`, FastAPI, Pydantic v2, `argon2-cffi`, `itsdangerous` / HMAC-SHA256
- **Queue & Scheduling:** Redis (`redis:7-alpine`), Celery Worker (`--pool=solo` on Windows), Celery Beat
- **Storage & Search:** SQLite (`WAL` mode + `FTS5` full-text index)
- **Local AI:** `faster-whisper` (`base`, `int8` CPU) + `Ollama` (`qwen3.5:4b`)
- **Exports & UI:** `fpdf2` (with local Noto Sans TTF fonts), vanilla HTML/JS + local CSS

---

## Architecture

```mermaid
flowchart LR
    UI["Offline Browser UI\n(index.html, app.css, icons.css)"] -->|"Cookies + X-CSRF-Token\nor Bearer Token"| API["FastAPI Backend\n(app/main.py, auth.py, rate_limit.py)"]
    API -->|"Extension, MIME,\nMagic Bytes, SHA-256"| VAL["Audio Validation\n(app/audio_validation.py)"]
    API -->|"WAL + FTS5\n(users, sessions, jobs)"| DB[("SQLite\ndatabase/jobs.db")]
    API -->|"Enqueue Task\n(queue: celery)"| REDIS[("Redis Broker\nlocalhost:6379")]
    BEAT["Celery Beat\n(Daily 03:00 Cleanup)"] -->|"cleanup_old_uploads"| REDIS
    REDIS --> WORKER["Celery Worker\n(--pool=solo)"]
    WORKER --> STT["Faster-Whisper\n(Local STT + Segments)"]
    WORKER --> LLM["Local Ollama\n(qwen3.5:4b)"]
    WORKER -->|"Results + FTS5 Index"| DB
    API -->|"NotoSans + Devanagari\nPDF, MD, CSV, JSON"| EXP["Exporters\n(app/exporters.py)"]
```

---

## Screenshots

| Sign In / Registration | Dashboard & Job History |
| :---: | :---: |
| ![Login](docs/screenshots/login.png) | ![Dashboard](docs/screenshots/dashboard.png) |

| Summary & Review | Timestamped Transcript |
| :---: | :---: |
| ![Summary](docs/screenshots/meeting-summary.png) | ![Transcript](docs/screenshots/transcript.png) |

| Grounded Q&A | Multilingual Export |
| :---: | :---: |
| ![Q&A](docs/screenshots/meeting-qa.png) | ![Export](docs/screenshots/export.png) |

See [docs/DEMO_GUIDE.md](docs/DEMO_GUIDE.md) for a step-by-step walkthrough.

---

## Installation & Windows Setup

Requires **Python 3.11+**, **Docker Desktop** (for Redis), and **Ollama**.

```powershell
# 1. Create virtual environment, install dependencies, and create .env
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env

# 2. Generate a persistent SESSION_SECRET_KEY (required when SINGLE_USER_MODE=False)
python -c "import secrets; print(secrets.token_urlsafe(48))"
# Paste the output into .env as SESSION_SECRET_KEY=<generated_value>

# 3. Start Redis (via Docker)
docker compose up -d redis

# 4. Start Ollama & pull the configured model
ollama serve
ollama pull qwen3.5:4b   # or set OLLAMA_MODEL in .env

# 5. Start Celery worker (Windows requires --pool=solo)
celery -A workers.celery_app worker --loglevel=info --pool=solo

# 6. Start Celery Beat scheduler (run only ONE Beat instance)
celery -A workers.celery_app beat --loglevel=info

# 7. Start FastAPI server & open http://127.0.0.1:8000
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### Key Configuration Options (`.env`)
- **`SINGLE_USER_MODE=False`** *(default)*: Multi-user authentication enforced; requires `SESSION_SECRET_KEY` (`>= 32` chars; all API workers must share the same secret). Set `SINGLE_USER_MODE=True` for login-free local single-user usage.
- **`COOKIE_SECURE=False`**: Local HTTP default; set `COOKIE_SECURE=True` behind HTTPS in multi-user deployments.
- **`ALLOW_LOCAL_SYNC_FALLBACK=False`**: Set `True` to run `run_audio_pipeline` synchronously inside `/upload` when Redis is unavailable.

---

## Running Tests

```powershell
# Run full automated pytest suite (61/61 passing)
.\.venv\Scripts\python.exe -m pytest -v tests/

# Check live dependency health
curl http://127.0.0.1:8000/health
```

- **Pytest:** `61 passed` across all 7 test files (`tests/test_api.py`, `tests/test_intelligence_and_exports.py`, `tests/test_phase2a_repairs.py`, `tests/test_phase2b_offline_and_pdf.py`, `tests/test_phase3_security.py`, `tests/test_storage.py`, `tests/test_validation.py`).
- **Live Integration:** Verified end-to-end against Docker Redis (`audio_pipeline_redis`), Celery Worker (`--pool=solo`), Celery Beat, FastAPI, Faster-Whisper, Ollama (`qwen3.5:4b`), and headless Chrome (`EXTERNAL_REQUESTS: []`).

---

## Security & Privacy

- **Password & Session Security:** Argon2id hashes (`argon2-cffi`), revocable server-side SQLite `sessions`, `HttpOnly` + `SameSite=Lax` cookies, and session-bound HMAC CSRF tokens + Origin/Referer validation. See [docs/SECURITY.md](docs/SECURITY.md).
- **Local Data & Processing:** Audio, SQLite (`database/jobs.db`), and AI inference stay on your machine. Files are not encrypted at rest by the application itself.

---

## Known Limitations

- **Compute & Speed:** CPU Whisper (`base`) and local LLM inference (`qwen3.5:4b`) depend on local CPU/RAM/GPU resources.
- **PDF Font Coverage:** Bundled Noto Sans fonts cover Latin and Devanagari/Hindi scripts; Arabic, CJK, Cyrillic, and emoji glyphs are not bundled.
- **Rate Limiter Scope:** `SlidingWindowRateLimiter` is in-memory per API process; multi-worker deployments (`API_WORKERS > 1`) should use Redis-backed or reverse-proxy rate limiting.
- **Async Queue Dependency:** Background queuing requires Redis + Celery unless `ALLOW_LOCAL_SYNC_FALLBACK=True` is set.

---

## Documentation

- [Final Report](docs/FINAL_REPORT.md)
- [Demo Guide](docs/DEMO_GUIDE.md)
- [Offline Operation Guide](docs/OFFLINE_OPERATION.md)
- [Security Architecture](docs/SECURITY.md)
- [Release Checklist](docs/RELEASE_CHECKLIST.md)
- [Performance Benchmarks](docs/PERFORMANCE.md)
- [Testing & Verification](docs/TESTING.md)
