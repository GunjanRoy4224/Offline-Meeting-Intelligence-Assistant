"""
Phase 2 & 3 tests: chunking, intelligence helpers, review edits, exports, and FTS5 Q&A isolation.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

import app.config as cfg
import app.db as db
from app.exporters import export_complete_json, export_minutes_markdown, export_minutes_pdf, export_tasks_csv
from app.main import app
from workers.processors.ollama_processor import create_sentence_chunks, extract_json_payload, strip_thinking_tags


@pytest.fixture()
def seeded_meeting(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "intel.db"
    monkeypatch.setattr(cfg, "DATABASE_FILE", db_file)
    monkeypatch.setattr(cfg, "SINGLE_USER_MODE", True)
    from app.rate_limit import rate_limiter
    rate_limiter.reset()
    db.init_database()

    job_id = "meeting-123"
    db.save_job(job_id, "weekly_sync.wav", "t1", status="completed", language="en", output_language="en")
    transcript = "Alice said we will migrate to PostgreSQL by Friday. Bob agreed to benchmark the API."
    segments = [
        {"start": 0.0, "end": 4.2, "text": "Alice said we will migrate to PostgreSQL by Friday."},
        {"start": 4.3, "end": 8.5, "text": "Bob agreed to benchmark the API."},
    ]
    tasks = [
        {"assignee": "Alice", "task": "Migrate database to PostgreSQL", "deadline": "Friday", "confidence": 0.9, "evidence": "migrate to PostgreSQL by Friday", "decision_maker": "Alice", "status": "pending"}
    ]
    summary = {"overview": "Weekly sync on DB migration.", "executive_summary": "Team agreed to migrate to PostgreSQL.", "main_discussion_points": ["Database migration"], "important_topics": ["PostgreSQL"], "key_outcomes": ["Migration approved"], "unresolved_questions": []}
    minutes = {"meeting_title": "weekly_sync.wav", "date_time": "Unknown", "attendees": ["Alice", "Bob"], "key_discussion_points": ["Database migration"], "unresolved_matters": []}
    decisions = [{"decision": "Migrate to PostgreSQL by Friday", "decision_maker": "Alice", "evidence": "we will migrate to PostgreSQL by Friday", "status": "pending_review"}]

    db.update_job(
        job_id,
        status="completed",
        transcript=transcript,
        segments_json=json.dumps(segments),
        tasks=json.dumps(tasks),
        summary_json=json.dumps(summary),
        minutes_json=json.dumps(minutes),
        decisions_json=json.dumps(decisions),
    )
    db.index_transcript_segments(job_id, segments, transcript)
    return job_id


def test_strip_thinking_and_extract_json():
    raw = '<think>internal reasoning</think>\n```json\n[{"assignee": "Alice", "task": "Deploy API"}]\n```'
    assert strip_thinking_tags(raw).startswith("```json")
    parsed = extract_json_payload(raw, expect_array=True)
    assert len(parsed) == 1
    assert parsed[0]["assignee"] == "Alice"


def test_sentence_chunking_preserves_timestamps():
    segs = [
        {"start": 0.0, "end": 2.0, "text": "First sentence is short."},
        {"start": 2.0, "end": 5.0, "text": "Second sentence is also short."},
        {"start": 5.0, "end": 8.0, "text": "Third sentence triggers chunk split here."},
    ]
    chunks = create_sentence_chunks(" ".join(s["text"] for s in segs), chunk_size=60, overlap=25, segments=segs)
    assert len(chunks) >= 2
    assert chunks[0]["start_sec"] == 0.0


def test_review_and_all_exports(seeded_meeting):
    job_id = seeded_meeting
    with TestClient(app) as client:
        # Save review edit
        rev = client.put(
            f"/meetings/{job_id}/review",
            json={"summary": {"executive_summary": "Confirmed: PostgreSQL migration approved."}},
        )
        assert rev.status_code == 200

        # Original transcript must remain untouched
        st = client.get(f"/status/{job_id}").json()
        assert "Alice said we will migrate" in st["transcript"]

        # Exports
        r_pdf = client.get(f"/meetings/{job_id}/export/pdf")
        assert r_pdf.status_code == 200
        assert r_pdf.content.startswith(b"%PDF")

        r_md = client.get(f"/meetings/{job_id}/export/md")
        assert r_md.status_code == 200
        assert "Confirmed: PostgreSQL migration approved." in r_md.text

        r_csv = client.get(f"/meetings/{job_id}/export/csv")
        assert r_csv.status_code == 200
        assert "Alice" in r_csv.text

        r_json = client.get(f"/meetings/{job_id}/export/json")
        assert r_json.status_code == 200
        assert r_json.json()["has_user_edits"] is True


def test_ask_meeting_grounded_and_isolated(seeded_meeting):
    job_id = seeded_meeting
    with patch("workers.processors.intelligence_processor.check_ollama_available", new=AsyncMock(return_value=(True, ["qwen3.5:4b"]))):
        with patch("workers.processors.intelligence_processor.call_ollama_generate", new=AsyncMock(return_value="Alice will migrate to PostgreSQL by Friday.")):
            with TestClient(app) as client:
                res = client.post(f"/meetings/{job_id}/ask", json={"question": "Who is migrating the database?"})
                assert res.status_code == 200
                body = res.json()
                assert "Alice" in body["answer"]
                assert len(body["citations"]) >= 1
