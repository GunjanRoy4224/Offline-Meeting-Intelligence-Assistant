# Release Checklist — Offline Meeting Intelligence Assistant (`feature/meeting-intelligence-upgrade`)

| Check | Status | Evidence / Notes |
| --- | --- | --- |
| Original repo untouched (`D:\proj\DS Projects\Offline-Meeting-Intelligence-Assistant`) | **PASS** | All work confined to `D:\proj\DS Projects\Offline-Meeting-Intelligence-Assistant-upgrade` |
| Final release audit completed | **PASS** | `docs/FINAL_RELEASE_AUDIT.md` |
| Session-bound CSRF token hardening | **PASS** | HMAC-bound `csrf:{session_id}:{nonce}` in `app/auth.py` + test in `tests/test_phase3_security.py` |
| Offline UI & local assets (`app.css`, `icons.css`, no CDNs) | **PASS** | `EXTERNAL_REQUESTS: []` in headless Chrome + `test_index_html_has_no_external_urls` |
| Multilingual Unicode PDF export (English + Hindi/Devanagari) | **PASS** | Bundled `NotoSans` + `NotoSansDevanagari` + `OFL.txt`; `test_phase2b_offline_and_pdf.py` |
| Browser E2E UI verification & genuine screenshots | **PASS** | 6 screenshots in `docs/screenshots/` (`login`, `dashboard`, `meeting-summary`, `transcript`, `meeting-qa`, `export`) |
| Live Redis, Celery Worker, Beat, Whisper & Ollama integration | **PASS** | `/health` `200 ok`, `inspect ping` `pong`, E2E upload → Q&A → PDF, cross-user `403`, fail-fast |
| Documentation (`README.md`, `SECURITY.md`, `OFFLINE_OPERATION.md`, `DEMO_GUIDE.md`) | **PASS** | Written & verified against `app/config.py` and `.env.example` |
| `.gitignore` & secret hygiene | **PASS** | Excludes `.env`, `*.db*`, `uploads/`, `logs/`, `.pytest_cache/`, `celerybeat-schedule*` |
| Full pytest suite after final edits | **PASS** | `.\.venv\Scripts\python.exe -m pytest -v tests/` (verified before Git commit) |
