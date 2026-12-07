"""
Celery worker tasks and reusable pipeline runner.
Handles idempotency, accurate retry state transitions, timestamped Whisper segments,
bounded-concurrency Ollama extraction, FTS5 indexing, and temp-file cleanup.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from app.config import RETAIN_AUDIO_ON_FAILURE
from app.db import get_job, index_transcript_segments, init_database, update_job
from workers.celery_app import celery_app
from workers.processors.intelligence_processor import (
    generate_meeting_minutes_async,
    generate_meeting_summary_async,
)
from workers.processors.ollama_processor import extract_tasks_from_transcript_async
from workers.processors.validation import validate_and_parse_tasks
from workers.processors.whisper_processor import transcribe_audio_detailed

logger = logging.getLogger(__name__)


def _run_async(coro: Any) -> Any:
    """Run an async coroutine safely from sync Celery or thread contexts."""
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    if loop.is_running():
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()
    return loop.run_until_complete(coro)


def _cleanup_file(file_path: str, job_id: str) -> None:
    try:
        Path(file_path).unlink(missing_ok=True)
        logger.info(f"[{job_id}] Temporary audio file deleted")
    except Exception as exc:
        logger.warning(f"[{job_id}] Could not delete temp file {file_path}: {exc}")


def run_audio_pipeline(
    file_path: str,
    job_id: str,
    language: Optional[str] = None,
    output_language: Optional[str] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
    owner_id: Optional[str] = None,
) -> dict[str, Any]:
    """Core pipeline executed by Celery worker (and reusable for local/integration tests)."""
    init_database()
    existing = get_job(job_id)
    if existing and existing.get("status") == "completed":
        logger.info(f"[{job_id}] Job already completed — skipping duplicate execution")
        return {"job_id": job_id, "status": "completed", "skipped_duplicate": True}

    t_total_start = time.perf_counter()

    # Step 1: Transcribe with Faster-Whisper
    update_kwargs: dict[str, Any] = {"status": "processing", "progress": "transcribing", "error": None}
    if owner_id:
        update_kwargs["owner_id"] = owner_id
    update_job(job_id, **update_kwargs)
    if progress_cb:
        progress_cb("transcribing")

    stt = transcribe_audio_detailed(file_path, language=language)
    transcript = stt["text"]
    segments = stt["segments"]
    detected_lang = stt["language"]
    if not transcript or not transcript.strip():
        raise ValueError("Transcription produced empty result")

    # Index segments into FTS5 immediately for meeting-isolated retrieval
    index_transcript_segments(job_id, segments, transcript)

    # Step 2: Extract action items with local Ollama
    update_job(
        job_id,
        status="processing",
        progress="extracting",
        language=detected_lang,
        audio_duration_sec=stt["duration"],
        transcript=transcript,
        segments_json=json.dumps(segments),
    )
    if progress_cb:
        progress_cb("extracting")

    ext_res = _run_async(
        extract_tasks_from_transcript_async(
            transcript,
            segments=segments,
            output_language=output_language,
        )
    )
    raw_tasks = ext_res["tasks"]
    warnings = list(ext_res.get("warnings", []))

    # Step 3: Validate tasks with Pydantic
    update_job(job_id, status="processing", progress="validating")
    if progress_cb:
        progress_cb("validating")

    t_val_start = time.perf_counter()
    validated_tasks = validate_and_parse_tasks(raw_tasks, job_id)
    validate_sec = round(time.perf_counter() - t_val_start, 4)
    tasks_list = [t.model_dump() for t in validated_tasks]

    # Step 4: Generate Meeting Summary & Structured Minutes (Phase 2 & Phase 3)
    update_job(job_id, status="processing", progress="summarizing")
    if progress_cb:
        progress_cb("summarizing")

    target_out_lang = output_language or detected_lang
    summary_res = _run_async(
        generate_meeting_summary_async(
            transcript,
            segments=segments,
            output_language=target_out_lang,
        )
    )
    warnings.extend(summary_res.get("warnings", []))

    job_row = get_job(job_id) or {}
    minutes_res = _run_async(
        generate_meeting_minutes_async(
            transcript=transcript,
            filename=job_row.get("filename", Path(file_path).name),
            tasks=tasks_list,
            summary=summary_res["summary"],
            output_language=target_out_lang,
        )
    )
    warnings.extend(minutes_res.get("warnings", []))

    timings = {
        "whisper_model_load_sec": stt["model_load_sec"],
        "whisper_transcribe_sec": stt["transcribe_sec"],
        "ollama_extract_sec": ext_res["extract_sec"],
        "ollama_summary_sec": summary_res["summary_sec"],
        "ollama_minutes_sec": minutes_res["minutes_sec"],
        "chunks_count": ext_res["chunks_count"],
        "validation_sec": validate_sec,
        "total_worker_sec": round(time.perf_counter() - t_total_start, 3),
    }

    update_job(
        job_id,
        status="completed",
        progress="completed",
        transcript=transcript,
        segments_json=json.dumps(segments),
        tasks=json.dumps(tasks_list),
        summary_json=json.dumps(summary_res["summary"], ensure_ascii=False),
        minutes_json=json.dumps(minutes_res["minutes"], ensure_ascii=False),
        decisions_json=json.dumps(minutes_res["decisions"], ensure_ascii=False),
        language=detected_lang,
        output_language=target_out_lang,
        audio_duration_sec=stt["duration"],
        timings_json=json.dumps(timings),
        warnings_json=json.dumps(warnings),
        completed_at=datetime.now(timezone.utc).isoformat(),
    )

    _cleanup_file(file_path, job_id)
    logger.info(f"[{job_id}] Processing complete in {timings['total_worker_sec']}s")
    return {
        "job_id": job_id,
        "status": "completed",
        "language": detected_lang,
        "output_language": target_out_lang,
        "transcript_length": len(transcript),
        "tasks_extracted": len(tasks_list),
        "tasks": tasks_list,
        "summary": summary_res["summary"],
        "minutes": minutes_res["minutes"],
        "decisions": minutes_res["decisions"],
        "warnings": warnings,
        "timings": timings,
    }


@celery_app.task(
    bind=True,
    name="workers.tasks.process_audio_task",
    max_retries=3,
    default_retry_delay=60,
)
def process_audio_task(
    self,
    file_path: str,
    job_id: str,
    language: Optional[str] = None,
    output_language: Optional[str] = None,
    owner_id: Optional[str] = None,
):
    logger.info(f"[{job_id}] Starting Celery task for {file_path}")

    def _on_progress(step: str) -> None:
        self.update_state(state="PROGRESS", meta={"current": step})

    try:
        return run_audio_pipeline(
            file_path=file_path,
            job_id=job_id,
            language=language,
            output_language=output_language,
            progress_cb=_on_progress,
            owner_id=owner_id,
        )
    except (FileNotFoundError, ValueError) as exc:
        error_msg = f"Invalid audio or input error: {exc}"
        logger.error(f"[{job_id}] {error_msg}")
        update_job(job_id, status="failed", progress="failed", error=error_msg)
        if not RETAIN_AUDIO_ON_FAILURE:
            _cleanup_file(file_path, job_id)
        raise
    except Exception as exc:
        retries = self.request.retries
        if retries < self.max_retries:
            next_attempt = retries + 1
            logger.warning(f"[{job_id}] Transient error (retry {next_attempt}/{self.max_retries}): {exc}")
            update_job(
                job_id,
                status="retrying",
                progress=f"retrying ({next_attempt}/{self.max_retries})",
                retry_count=next_attempt,
                error=f"Transient error (retrying {next_attempt}/{self.max_retries}): {exc}",
            )
            raise self.retry(exc=exc, countdown=60)

        error_msg = f"Processing failed after {self.max_retries} retries: {exc}"
        logger.error(f"[{job_id}] {error_msg}", exc_info=True)
        update_job(job_id, status="failed", progress="failed", error=error_msg)
        if not RETAIN_AUDIO_ON_FAILURE:
            _cleanup_file(file_path, job_id)
        raise


@celery_app.task(name="workers.tasks.cleanup_old_uploads")
def cleanup_old_uploads(days: int = 7) -> dict[str, Any]:
    from app.config import UPLOAD_DIR
    from app.db import get_active_job_ids

    cutoff = time.time() - (days * 86400)
    active_ids = get_active_job_ids()
    deleted_count = 0
    skipped_active = 0
    errors: list[str] = []

    for file_path in UPLOAD_DIR.glob("*"):
        if not file_path.is_file():
            continue
        # Never delete files belonging to active queued/processing/retrying jobs
        if any(file_path.name.startswith(f"{jid}_") for jid in active_ids):
            skipped_active += 1
            continue
        if file_path.stat().st_mtime < cutoff:
            try:
                file_path.unlink()
                deleted_count += 1
            except Exception as exc:
                msg = f"Could not delete {file_path}: {exc}"
                logger.warning(msg)
                errors.append(msg)

    return {
        "deleted_count": deleted_count,
        "skipped_active": skipped_active,
        "errors": errors,
    }
