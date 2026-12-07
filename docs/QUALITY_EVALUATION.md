# Quality Evaluation Report

## 1. Sample Meeting End-to-End Qualitative Verification (`scripts/benchmark_e2e.py`)
- **Language Detection:** Correctly detected `en` (`probability = 0.9984`) on a `37.76s` spoken sample.
- **Action-Item Extraction (`3/3` tasks):**
  1. `Alice` — *"Finalize the post-grasql database schema and migrations"* (with verbatim evidence excerpt).
  2. `Bob` — *"Benchmark the FAST API upload endpoint and share latency numbers"*.
  3. `Unassigned` — *"Send any remaining feedback regarding Spanish audio support"*.
  *(Note: Whisper transcribed "PostgreSQL" as `post-grasql` and "Ollama" as `Alama` on synthetic SAPI TTS audio, and `validate_deadline` fell back to `TBD` for `"Friday"`, `"Next Tuesday"`, and `"Tomorrow afternoon"`.)*
- **Decision vs. Unresolved Separation:** Correctly separated agreed decision (*"Keep all AI processing completely local"*, `decision_maker: "Unknown"`) from unresolved question (*"Whether to support Spanish audio in the next milestone"*).
- **Grounded Q&A (`Ask This Meeting`):**
  - Answerable query (*"Who is responsible for the PostgreSQL database schema?"*) $\rightarrow$ Answered *"Alice is responsible..."* with `2` timestamped citations.
  - Unanswerable query (*"What was the marketing budget approved for Q4?"*) $\rightarrow$ Correctly refused: `"The meeting transcript does not provide enough information to answer this."`

## 2. Known Limitations
- **No Speaker Diarization:** Decision makers are marked `"Unknown"` unless explicitly named in the transcript text.
- **Relative Deadline Normalization:** Weekday names (`Friday`, `Next Tuesday`) currently fall back to `TBD` in `workers/processors/validation.py` unless formatted as `YYYY-MM-DD` or `by <day>`.
- **Multilingual Quality:** Non-English transcription/summarization depends on `Faster-Whisper` model size (`base`) and `qwen3.5:4b` multilingual capability; non-English benchmark runs were not executed in this session due to lack of local non-English audio fixtures.
