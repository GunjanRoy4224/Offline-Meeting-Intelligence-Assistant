# Offline Operation Guide (`docs/OFFLINE_OPERATION.md`)

## 1. Setup vs. Runtime Network Requirements

| Phase | Internet Needed? | Details |
| --- | --- | --- |
| **Initial Setup (One-Time)** | **Yes** | Installing Python packages (`pip install -r requirements.txt`), pulling the Docker `redis:7-alpine` image, downloading the Faster-Whisper model (`base`), and pulling the Ollama model (`ollama pull qwen3.5:4b`). |
| **Normal Runtime Operation** | **No (100% Offline)** | Once dependencies and local models are cached, all web UI assets, transcription, LLM extraction/Q&A, SQLite FTS5 search, and Unicode PDF exports run locally with zero outbound network requests. |

---

## 2. Local Assets & Services Used at Runtime
- **Frontend UI (`app/static/`):** Serves `index.html`, `/static/css/app.css`, and `/static/css/icons.css` directly from FastAPI. No Tailwind CDN, FontAwesome CDN, or Google Fonts requests exist.
- **PDF Fonts (`app/assets/fonts/`):** Bundles `NotoSans-Regular.ttf`, `NotoSans-Bold.ttf`, `NotoSansDevanagari-Regular.ttf`, `NotoSansDevanagari-Bold.ttf`, and `OFL.txt` locally (never downloaded at startup).
- **Local Services:** FastAPI (`127.0.0.1:8000`), SQLite (`database/jobs.db`, WAL + FTS5), Redis (`localhost:6379`), Celery Worker + Beat, Faster-Whisper (CPU/GPU local), and Ollama (`http://localhost:11434`, `qwen3.5:4b`).

---

## 3. Verification Performed
- **Browser Network Audit (Headless Chrome + Playwright):** Loaded `/`, registered, uploaded audio, opened Summary/Transcript/Q&A/Export tabs, and logged out while recording every HTTP request. Result: **`EXTERNAL_REQUESTS: []`** (zero external calls).
- **Static & Unit Checks:** `test_index_html_has_no_external_urls`, `test_local_frontend_assets_served`, `test_all_index_icons_and_classes_exist_locally`, and `test_app_serves_ui_without_external_network` all pass.

---

## 4. Known Offline Limitations
- **Initial Model Cache:** Faster-Whisper downloads model weights on first run if not pre-cached; pre-run once while online before disconnecting.
- **PDF Script Coverage:** Bundled Noto fonts cover Latin and Devanagari/Hindi scripts; Arabic, CJK, Cyrillic, and emoji glyphs are not bundled.
