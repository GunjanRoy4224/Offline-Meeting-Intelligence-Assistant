# Demo Guide — Offline Meeting Intelligence Assistant (`docs/DEMO_GUIDE.md`)

## 1. Start Local Services
1. Ensure Redis is running: `docker compose up -d redis`
2. Ensure Ollama is running with `qwen3.5:4b`: `ollama serve`
3. Start Celery worker: `celery -A workers.celery_app worker --loglevel=info --pool=solo`
4. Start Celery Beat (single instance): `celery -A workers.celery_app beat --loglevel=info`
5. Start FastAPI: `uvicorn app.main:app --host 127.0.0.1 --port 8000`
6. Open `http://127.0.0.1:8000` in your browser.

*(For login-free single-user local demos, set `SINGLE_USER_MODE=True` in `.env`. For synchronous processing without Redis, set `ALLOW_LOCAL_SYNC_FALLBACK=True`.)*

---

## 2. End-to-End User Walkthrough
1. **Register / Sign In:** Create an account in **Create Account** (Argon2id hashed) or sign in.
   - Screenshot: [login.png](screenshots/login.png)
2. **Upload or Record Audio:** Drag & drop a `.wav`, `.mp3`, `.ogg`, `.flac`, `.m4a`, or `.webm` meeting recording (or click **Start Meeting** for live browser recording). Optionally choose transcription and output languages.
3. **Monitor Progress:** Watch the Meeting History table update from `queued` → `processing` → `100% Completed`. Filter meetings by filename/status or delete unwanted entries.
   - Screenshot: [dashboard.png](screenshots/dashboard.png)
4. **Inspect Summary, Minutes, Decisions & Tasks:** Click any completed row to open the Meeting Details modal, edit the executive summary or action items, approve/reject decisions, and save changes (`Source: User-Edited`).
   - Screenshot: [meeting-summary.png](screenshots/meeting-summary.png)
5. **Inspect Timestamped Transcript:** Switch to the **Transcript** tab to review Whisper segments with start/end timestamps.
   - Screenshot: [transcript.png](screenshots/transcript.png)
6. **Ask This Meeting (Grounded Q&A):** Switch to **Ask This Meeting**, enter a question (e.g., `"What will Alice do?"`), and review the grounded answer with transcript citations.
   - Screenshot: [meeting-qa.png](screenshots/meeting-qa.png)
7. **Export:** Switch to **Export** to download **PDF** (Unicode Latin + Hindi/Devanagari), **Markdown**, **CSV**, or **JSON**.
   - Screenshot: [export.png](screenshots/export.png)
