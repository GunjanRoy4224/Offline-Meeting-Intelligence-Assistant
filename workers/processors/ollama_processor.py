"""
Local Ollama LLM processor for action-item & decision extraction.
Uses bounded concurrency, shared httpx.AsyncClient, sentence-aware chunking,
robust JSON parsing (handling thinking tags), and partial-failure reporting.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Optional

import httpx

from app.config import (
    OLLAMA_HOST,
    OLLAMA_MAX_CONCURRENCY,
    OLLAMA_MODEL,
    OLLAMA_NUM_PREDICT,
    OLLAMA_TEMPERATURE,
    OLLAMA_TIMEOUT,
    OLLAMA_TOP_K,
    OLLAMA_TOP_P,
    TRANSCRIPT_CHUNK_OVERLAP,
    TRANSCRIPT_CHUNK_SIZE,
)

logger = logging.getLogger(__name__)

_THINK_TAG_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)


def strip_thinking_tags(text: str) -> str:
    return _THINK_TAG_RE.sub("", text or "").strip()


def extract_json_payload(text: str, expect_array: bool = True) -> Any:
    """Extract JSON array or object from raw LLM response."""
    cleaned = strip_thinking_tags(text)
    if not cleaned:
        return [] if expect_array else {}

    # Strip markdown code fences if present
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)

    try:
        parsed = json.loads(cleaned)
        if expect_array and isinstance(parsed, list):
            return parsed
        if not expect_array and isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    pattern = r"\[[\s\S]*\]" if expect_array else r"\{[\s\S]*\}"
    match = re.search(pattern, cleaned)
    if match:
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            pass
    return [] if expect_array else {}


def create_sentence_chunks(
    transcript: str,
    chunk_size: int = TRANSCRIPT_CHUNK_SIZE,
    overlap: int = TRANSCRIPT_CHUNK_OVERLAP,
    segments: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """
    Split transcript along sentence boundaries with bounded overlap and optional
    timestamp mapping from Whisper segments.
    """
    text = (transcript or "").strip()
    if not text:
        return []

    if segments:
        chunks: list[dict[str, Any]] = []
        buf: list[str] = []
        buf_len = 0
        start_sec = float(segments[0].get("start", 0.0))
        end_sec = float(segments[0].get("end", 0.0))

        for seg in segments:
            seg_txt = str(seg.get("text", "")).strip()
            if not seg_txt:
                continue
            if buf and buf_len + len(seg_txt) + 1 > chunk_size:
                chunks.append(
                    {
                        "text": " ".join(buf),
                        "start_sec": round(start_sec, 2),
                        "end_sec": round(end_sec, 2),
                    }
                )
                # Keep trailing segments up to overlap chars
                overlap_buf: list[str] = []
                overlap_len = 0
                for prev in reversed(buf):
                    if overlap_len + len(prev) > overlap:
                        break
                    overlap_buf.insert(0, prev)
                    overlap_len += len(prev) + 1
                buf = overlap_buf + [seg_txt]
                buf_len = sum(len(x) + 1 for x in buf)
                start_sec = float(seg.get("start", start_sec))
                end_sec = float(seg.get("end", end_sec))
            else:
                buf.append(seg_txt)
                buf_len += len(seg_txt) + 1
                end_sec = float(seg.get("end", end_sec))
        if buf:
            chunks.append(
                {
                    "text": " ".join(buf),
                    "start_sec": round(start_sec, 2),
                    "end_sec": round(end_sec, 2),
                }
            )
        return chunks

    sentences = re.split(r"(?<=[.!?।])\s+", text)
    chunks = []
    current = ""
    for sent in sentences:
        if current and len(current) + len(sent) + 1 > chunk_size:
            chunks.append({"text": current.strip(), "start_sec": None, "end_sec": None})
            tail = current[-overlap:].strip() if overlap > 0 else ""
            current = f"{tail} {sent}".strip()
        else:
            current = f"{current} {sent}".strip() if current else sent
    if current.strip():
        chunks.append({"text": current.strip(), "start_sec": None, "end_sec": None})
    return chunks


async def check_ollama_available(client: httpx.AsyncClient) -> tuple[bool, list[str]]:
    try:
        resp = await client.get(f"{OLLAMA_HOST}/api/tags", timeout=5.0)
        if resp.status_code != 200:
            return False, []
        models = [m.get("name", "") for m in resp.json().get("models", [])]
        return True, models
    except Exception as exc:
        logger.warning(f"Ollama health check failed: {exc}")
        return False, []


async def call_ollama_generate(
    client: httpx.AsyncClient,
    prompt: str,
    model: str = OLLAMA_MODEL,
    num_predict: int = OLLAMA_NUM_PREDICT,
    temperature: float = OLLAMA_TEMPERATURE,
) -> str:
    payload = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "think": False,
        "options": {
            "temperature": temperature,
            "top_p": OLLAMA_TOP_P,
            "top_k": OLLAMA_TOP_K,
            "num_predict": num_predict,
        },
    }
    resp = await client.post(f"{OLLAMA_HOST}/api/generate", json=payload, timeout=float(OLLAMA_TIMEOUT))
    resp.raise_for_status()
    return resp.json().get("response", "")


async def _extract_chunk_tasks(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    chunk: dict[str, Any],
    chunk_idx: int,
    output_language: Optional[str],
) -> tuple[list[dict[str, Any]], Optional[str]]:
    lang_hint = f"Respond with task descriptions in {output_language}." if output_language else "Keep task descriptions in the transcript's language."
    prompt = f"""Extract concrete action items from the meeting transcript chunk below.
Rules:
- Only extract tasks that are explicitly stated or clearly assigned in the text.
- Never invent people, assignees, or deadlines. If unknown, use "Unassigned" for assignee, "Unknown" for decision_maker, and "TBD" for deadline.
- Include a short verbatim supporting excerpt in "evidence".
- {lang_hint}

Return ONLY a valid JSON array of objects with keys:
"assignee", "task", "deadline", "confidence", "evidence", "decision_maker".
If no action items exist, return [].

Transcript chunk:
\"\"\"{chunk['text']}\"\"\"

JSON array:"""

    async with sem:
        try:
            raw = await call_ollama_generate(client, prompt)
            items = extract_json_payload(raw, expect_array=True)
            if not isinstance(items, list):
                return [], f"Chunk {chunk_idx}: non-list JSON returned"
            enriched = []
            for item in items:
                if isinstance(item, dict):
                    item["timestamp_start"] = chunk.get("start_sec")
                    item["timestamp_end"] = chunk.get("end_sec")
                    enriched.append(item)
            return enriched, None
        except Exception as exc:
            logger.warning(f"Chunk {chunk_idx} extraction failed: {exc}")
            return [], f"Chunk {chunk_idx} failed: {type(exc).__name__}"


def _deduplicate_tasks(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str]] = set()
    unique: list[dict[str, Any]] = []
    for t in tasks:
        assignee = str(t.get("assignee", "unassigned")).strip().lower()
        desc_norm = re.sub(r"\s+", " ", str(t.get("task", "")).strip().lower())[:45]
        key = (assignee, desc_norm)
        if desc_norm and key not in seen:
            seen.add(key)
            unique.append(t)
    return unique


async def extract_tasks_from_transcript_async(
    transcript: str,
    segments: Optional[list[dict[str, Any]]] = None,
    output_language: Optional[str] = None,
) -> dict[str, Any]:
    """Extract deduplicated tasks with bounded concurrency and partial-failure warnings."""
    t0 = time.perf_counter()
    chunks = create_sentence_chunks(transcript, segments=segments)
    if not chunks:
        return {"tasks": [], "warnings": [], "chunks_count": 0, "extract_sec": 0.0}

    sem = asyncio.Semaphore(max(1, OLLAMA_MAX_CONCURRENCY))
    warnings: list[str] = []

    async with httpx.AsyncClient() as client:
        ok, installed = await check_ollama_available(client)
        if not ok:
            raise ConnectionError(f"Ollama server unreachable at {OLLAMA_HOST}")
        if OLLAMA_MODEL not in installed:
            logger.warning(f"Configured model '{OLLAMA_MODEL}' not in installed Ollama tags {installed}")

        results = await asyncio.gather(
            *[
                _extract_chunk_tasks(client, sem, ch, idx, output_language)
                for idx, ch in enumerate(chunks)
            ]
        )

    all_items: list[dict[str, Any]] = []
    for items, warn in results:
        all_items.extend(items)
        if warn:
            warnings.append(warn)

    deduped = _deduplicate_tasks(all_items)
    return {
        "tasks": deduped,
        "warnings": warnings,
        "chunks_count": len(chunks),
        "extract_sec": round(time.perf_counter() - t0, 3),
    }


def extract_tasks_from_transcript(
    transcript: str,
    segments: Optional[list[dict[str, Any]]] = None,
    output_language: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Backward-compatible wrapper returning extracted task dicts."""
    return asyncio.run(
        extract_tasks_from_transcript_async(transcript, segments=segments, output_language=output_language)
    )["tasks"]
