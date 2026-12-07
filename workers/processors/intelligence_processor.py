"""
Meeting Intelligence Processor (Phase 2 & Phase 3):
- Hierarchical Automatic Meeting Summary
- Structured Meeting Minutes & Decision Extraction (grounded in transcript, no speaker hallucination)
- Grounded Ask This Meeting Q&A using SQLite FTS5 + local Ollama
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Optional

import httpx

from app.config import OLLAMA_MAX_CONCURRENCY, TRANSCRIPT_CHUNK_SIZE
from app.db import search_transcript_fts
from workers.processors.ollama_processor import (
    call_ollama_generate,
    check_ollama_available,
    create_sentence_chunks,
    extract_json_payload,
    strip_thinking_tags,
)

logger = logging.getLogger(__name__)


def _lang_instruction(output_language: Optional[str]) -> str:
    if output_language and output_language.strip().lower() not in ("", "auto", "same"):
        return f"Write all generated fields in {output_language}."
    return "Write all generated fields in the same language as the meeting transcript."


async def generate_meeting_summary_async(
    transcript: str,
    segments: Optional[list[dict[str, Any]]] = None,
    output_language: Optional[str] = None,
) -> dict[str, Any]:
    """Generate structured meeting summary (hierarchical for long transcripts)."""
    t0 = time.perf_counter()
    if not transcript or not transcript.strip():
        return {"summary": {}, "summary_sec": 0.0, "warnings": ["Empty transcript"]}

    lang_instr = _lang_instruction(output_language)
    chunks = create_sentence_chunks(transcript, chunk_size=TRANSCRIPT_CHUNK_SIZE, overlap=150, segments=segments)
    warnings: list[str] = []

    async with httpx.AsyncClient() as client:
        ok, _ = await check_ollama_available(client)
        if not ok:
            raise ConnectionError("Ollama server unreachable for summarization")

        if len(chunks) <= 1:
            source_text = chunks[0]["text"] if chunks else transcript
        else:
            # Hierarchical step: summarize each chunk with bounded concurrency
            sem = asyncio.Semaphore(max(1, OLLAMA_MAX_CONCURRENCY))

            async def _sum_chunk(idx: int, ch_text: str) -> str:
                async with sem:
                    p = (
                        f"Summarize the key points, topics, outcomes, and open questions from this meeting section "
                        f"in 3-5 concise bullet points. Ground strictly in the text; do not invent facts. {lang_instr}\n\n"
                        f'Section:\n"""{ch_text}"""\n\nSummary bullets:'
                    )
                    try:
                        return strip_thinking_tags(await call_ollama_generate(client, p, num_predict=400))
                    except Exception as exc:
                        warnings.append(f"Summary chunk {idx} failed: {type(exc).__name__}")
                        return ""

            section_summaries = await asyncio.gather(
                *[_sum_chunk(i, ch["text"]) for i, ch in enumerate(chunks)]
            )
            combined = "\n\n".join(s for s in section_summaries if s)
            source_text = combined if combined else transcript[:TRANSCRIPT_CHUNK_SIZE]

        final_prompt = f"""Produce a structured JSON meeting summary grounded ONLY in the content below.
Do not invent facts, dates, attendees, or decisions. {lang_instr}

Return ONLY a valid JSON object with keys:
- "overview": string (1-2 sentences)
- "executive_summary": string (3-4 sentences)
- "main_discussion_points": list of strings
- "important_topics": list of strings
- "key_outcomes": list of strings
- "unresolved_questions": list of strings

Content:
\"\"\"{source_text}\"\"\"

JSON object:"""

        raw = await call_ollama_generate(client, final_prompt, num_predict=900)
        parsed = extract_json_payload(raw, expect_array=False)
        if not isinstance(parsed, dict) or not parsed:
            warnings.append("Summary JSON fallback used")
            parsed = {
                "overview": strip_thinking_tags(raw)[:400] or "Summary unavailable.",
                "executive_summary": "",
                "main_discussion_points": [],
                "important_topics": [],
                "key_outcomes": [],
                "unresolved_questions": [],
            }

    return {
        "summary": parsed,
        "summary_sec": round(time.perf_counter() - t0, 3),
        "warnings": warnings,
    }


async def generate_meeting_minutes_async(
    transcript: str,
    filename: str,
    tasks: list[dict[str, Any]],
    summary: dict[str, Any],
    output_language: Optional[str] = None,
) -> dict[str, Any]:
    """Generate structured meeting minutes & decisions (distinct from proposed ideas)."""
    t0 = time.perf_counter()
    lang_instr = _lang_instruction(output_language)
    excerpt = transcript[:3500]
    tasks_preview = json.dumps(tasks[:15], ensure_ascii=False)
    warnings: list[str] = []

    prompt = f"""Generate structured meeting minutes and extract agreed decisions from the transcript below.
Rules:
- Distinguish clearly between agreed "decisions" vs "proposed_ideas" vs "discussion_points". Do NOT turn every idea into an agreed decision.
- Only list "attendees" if names are explicitly mentioned in the transcript; otherwise [].
- Only include "date_time" if explicitly stated in the transcript; otherwise "Unknown".
- If the decision maker is not explicitly stated, set "decision_maker" to "Unknown". Never guess speaker identity.
- {lang_instr}

Return ONLY a valid JSON object with keys:
- "meeting_title": string (default "{filename}")
- "date_time": string
- "attendees": list of strings
- "agenda_topics": list of strings
- "key_discussion_points": list of strings
- "proposed_ideas": list of strings
- "decisions": list of objects {{"decision": str, "decision_maker": str, "evidence": str, "status": "pending_review"}}
- "unresolved_matters": list of strings
- "follow_up_requirements": list of strings

Summary context:
{json.dumps(summary, ensure_ascii=False)}

Extracted action items:
{tasks_preview}

Transcript excerpt:
\"\"\"{excerpt}\"\"\"

JSON object:"""

    async with httpx.AsyncClient() as client:
        ok, _ = await check_ollama_available(client)
        if not ok:
            raise ConnectionError("Ollama server unreachable for meeting minutes")
        raw = await call_ollama_generate(client, prompt, num_predict=1024)
        parsed = extract_json_payload(raw, expect_array=False)
        if not isinstance(parsed, dict) or not parsed:
            warnings.append("Minutes JSON fallback used")
            parsed = {
                "meeting_title": filename,
                "date_time": "Unknown",
                "attendees": [],
                "agenda_topics": summary.get("important_topics", []),
                "key_discussion_points": summary.get("main_discussion_points", []),
                "proposed_ideas": [],
                "decisions": [],
                "unresolved_matters": summary.get("unresolved_questions", []),
                "follow_up_requirements": [],
            }

    decisions = parsed.get("decisions", [])
    if not isinstance(decisions, list):
        decisions = []
    for d in decisions:
        if isinstance(d, dict):
            d.setdefault("decision_maker", "Unknown")
            d.setdefault("evidence", "")
            d.setdefault("status", "pending_review")

    return {
        "minutes": parsed,
        "decisions": decisions,
        "minutes_sec": round(time.perf_counter() - t0, 3),
        "warnings": warnings,
    }


async def answer_meeting_question_async(
    job_id: str,
    question: str,
    output_language: Optional[str] = None,
    owner_id: Optional[str] = None,
) -> dict[str, Any]:
    """Answer a user question grounded strictly in FTS5-retrieved passages of job_id."""
    t0 = time.perf_counter()
    t_ret = time.perf_counter()
    passages = search_transcript_fts(job_id, question, limit=5, owner_id=owner_id)
    retrieval_sec = round(time.perf_counter() - t_ret, 4)

    if not passages:
        return {
            "answer": "The meeting transcript does not provide enough information to answer this.",
            "citations": [],
            "retrieval_sec": retrieval_sec,
            "llm_sec": 0.0,
            "total_sec": round(time.perf_counter() - t0, 4),
        }

    context_lines = []
    citations = []
    for p in passages:
        st = float(p.get("start_sec") or 0.0)
        en = float(p.get("end_sec") or 0.0)
        txt = str(p.get("content", "")).strip()
        context_lines.append(f"[{st:.1f}s - {en:.1f}s] {txt}")
        citations.append({"start_sec": st, "end_sec": en, "excerpt": txt})

    lang_rule = (
        f"Answer in {output_language}."
        if output_language and output_language.strip().lower() not in ("", "auto")
        else "Answer in the language of the user's question (or the transcript language if clearer)."
    )

    prompt = f"""Answer the question using ONLY the retrieved meeting transcript passages below.
If the passages do not contain enough information to answer, reply EXACTLY:
"The meeting transcript does not provide enough information to answer this."
Do not invent facts, names, or deadlines. {lang_rule}

Retrieved passages:
{chr(10).join(context_lines)}

Question: {question}

Grounded Answer:"""

    t_llm = time.perf_counter()
    async with httpx.AsyncClient() as client:
        ok, _ = await check_ollama_available(client)
        if not ok:
            raise ConnectionError("Ollama server unreachable for Q&A")
        answer = strip_thinking_tags(await call_ollama_generate(client, prompt, num_predict=450, temperature=0.1))
    llm_sec = round(time.perf_counter() - t_llm, 3)

    if not answer:
        answer = "The meeting transcript does not provide enough information to answer this."

    return {
        "answer": answer,
        "citations": citations,
        "retrieval_sec": retrieval_sec,
        "llm_sec": llm_sec,
        "total_sec": round(time.perf_counter() - t0, 3),
    }
