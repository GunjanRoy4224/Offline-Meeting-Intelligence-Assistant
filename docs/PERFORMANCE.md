# Performance Benchmark Report

**Environment:**
- **OS:** Windows 10/11 (`Windows-10-10.0.26300-SP0`), Python `3.11.9`
- **Whisper:** `faster-whisper 1.2.1` (`base`, `device=cpu`, `compute_type=int8`, `vad_filter=True`)
- **Local LLM:** `Ollama` (`qwen3.5:4b`, `3.3 GB`)
- **Database:** SQLite (`WAL` mode + `FTS5`)

---

## 1. End-to-End Sample Meeting Benchmark (`scripts/benchmark_e2e.py`)
- **Input:** `37.76s` spoken English WAV (`1,665,384` bytes, `1` chunk, `6` Whisper segments)

| Stage | Measured Time (s) | Notes |
|---|---:|---|
| Whisper Model Load (cold) | `3.211s` | Cached in-process afterward (`0.0s` warm) |
| Whisper Transcription | `12.044s` | Real-Time Factor (RTF) = `0.319` |
| Ollama Action-Item Extraction | `28.179s` | `qwen3.5:4b`, `3` tasks extracted |
| Ollama Meeting Summary | `10.464s` | Structured JSON summary |
| Ollama Meeting Minutes & Decisions | `10.858s` | Minutes + `1` decision |
| Pydantic Validation | `0.0128s` | `3/3` tasks valid |
| **Total Worker Pipeline** | **`64.997s`** | Includes temp audio cleanup |
| FTS5 Retrieval + Q&A (Answerable) | `2.132s` | Retrieval `0.0253s` + LLM `2.107s` |
| FTS5 Retrieval + Q&A (Absent Info) | `1.805s` | Retrieval `0.0105s` + LLM `1.794s` |
| Exports (PDF + MD + CSV + JSON) | `0.1025s` | `2,179` B PDF, `1,747` ch MD, `639` ch CSV, `6,176` ch JSON |

---

## 2. FastAPI `/upload` Acceptance Latency (`n = 20` sequential `TestClient` requests)
- **Payload:** `3.2 KB` valid WAV + mocked Celery `.delay()`
- **Mean:** `70.68 ms` | **Median (P50):** `68.79 ms` | **P95:** `92.90 ms` | **Max:** `118.55 ms`

---

## 3. Baseline vs. Upgraded Comparison
| Dimension | Baseline (`71361a9`) | Upgraded (`feature/meeting-intelligence-upgrade`) |
|---|---|---|
| Automated Tests | `9` (validation only) | `61` (API, storage/WAL/FTS5, validation, intelligence, offline UI/PDF, security) |
| Redis-Down Upload Behavior | Returned HTTP `202`, job stuck in `queued` | Returns HTTP `503`, marks `failed`, deletes temp file |
| Upload Validation | MIME header only | Extension + MIME + magic bytes + non-empty + SHA-256 dedup |
| Whisper Segments & Language | Flat string, hardcoded `en` | Timestamped segments + auto-detect / multilingual |
| Meeting Intelligence & Exports | Action items only | Summary, Minutes, Decisions, FTS5 Q&A, Review/Edit, PDF/MD/CSV/JSON |
| Multi-User Security & Offline UI | None; external CDNs | Argon2id auth, SQLite sessions, HMAC CSRF, `owner_id` isolation, 100% local assets |
