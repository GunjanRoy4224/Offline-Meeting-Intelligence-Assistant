"""
Reproducible End-to-End Benchmark & Demonstration Script.
Generates a local spoken WAV sample (via Windows SAPI), runs the full
Faster-Whisper + Ollama (qwen3.5:4b) + Pydantic + SQLite FTS5 + Export pipeline,
and measures real stage-by-stage latencies.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.config as cfg
import app.db as db
from app.exporters import export_complete_json, export_minutes_markdown, export_minutes_pdf, export_tasks_csv
from workers.processors.intelligence_processor import answer_meeting_question_async
from workers.tasks import run_audio_pipeline

SAMPLE_MEETING_SCRIPT = (
    "Good morning everyone. Today is our sprint planning meeting for the Offline Meeting Assistant. "
    "First, Alice will finalize the PostgreSQL database schema and migrations by Friday. "
    "Second, Bob will benchmark the FastAPI upload endpoint and share latency numbers next Tuesday. "
    "We agreed as a team to keep all AI processing completely local using Faster-Whisper and Ollama. "
    "One unresolved question is whether we should support Spanish audio in the next milestone. "
    "Please send any remaining feedback by tomorrow afternoon. Thanks everyone."
)


def synthesize_sample_wav(out_wav: Path) -> None:
    ps_script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        f"$s.SetOutputToWaveFile('{out_wav}'); "
        f"$s.Speak('{SAMPLE_MEETING_SCRIPT}'); "
        "$s.Dispose()"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", ps_script], check=True)


def main() -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="omia_bench_"))
    wav_path = tmp_dir / "sample_meeting.wav"
    synthesize_sample_wav(wav_path)

    cfg.DATABASE_FILE = tmp_dir / "bench_jobs.db"
    db.init_database()

    job_id = "bench-sample-001"
    # Copy wav so run_audio_pipeline cleanup doesn't delete our reference copy
    run_wav = tmp_dir / "run_sample.wav"
    run_wav.write_bytes(wav_path.read_bytes())

    db.save_job(job_id, "sample_meeting.wav", "bench-local", status="queued", language="auto", output_language="English")

    t0 = time.perf_counter()
    res = run_audio_pipeline(str(run_wav), job_id, language="auto", output_language="English")
    total_e2e = round(time.perf_counter() - t0, 3)

    # Q&A benchmarks: answerable + absent
    qa_hit = asyncio.run(answer_meeting_question_async(job_id, "Who is responsible for the PostgreSQL database schema?"))
    qa_miss = asyncio.run(answer_meeting_question_async(job_id, "What was the marketing budget approved for Q4?"))

    # Exports
    job = db.get_job(job_id)
    t_exp = time.perf_counter()
    pdf_bytes = export_minutes_pdf(job)
    md_text = export_minutes_markdown(job)
    csv_text = export_tasks_csv(job)
    json_text = export_complete_json(job)
    export_sec = round(time.perf_counter() - t_exp, 4)

    report = {
        "environment": {
            "os": platform.platform(),
            "python": sys.version.split()[0],
            "whisper_model": cfg.WHISPER_MODEL_SIZE,
            "ollama_model": cfg.OLLAMA_MODEL,
        },
        "audio_bytes": wav_path.stat().st_size,
        "audio_duration_sec": job.get("audio_duration_sec"),
        "detected_language": res.get("language"),
        "transcript": job.get("transcript"),
        "timings": res.get("timings"),
        "export_sec": export_sec,
        "total_e2e_sec": total_e2e,
        "tasks_extracted": res.get("tasks_extracted"),
        "tasks": res.get("tasks"),
        "summary": res.get("summary"),
        "decisions": res.get("decisions"),
        "qa_answerable": qa_hit,
        "qa_absent": qa_miss,
        "export_sizes": {
            "pdf_bytes": len(pdf_bytes),
            "md_chars": len(md_text),
            "csv_chars": len(csv_text),
            "json_chars": len(json_text),
        },
        "warnings": res.get("warnings"),
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
