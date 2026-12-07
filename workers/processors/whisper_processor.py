"""
Faster-Whisper speech-to-text processor with singleton model caching,
multilingual detection/selection, timestamped segments, and stage timings.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Optional

from faster_whisper import WhisperModel

from app.config import WHISPER_COMPUTE_TYPE, WHISPER_DEVICE, WHISPER_LANGUAGE, WHISPER_MODEL_SIZE

logger = logging.getLogger(__name__)

_model_cache: dict[tuple[str, str, str], WhisperModel] = {}


def get_whisper_model(
    model_size: str = WHISPER_MODEL_SIZE,
    device: str = WHISPER_DEVICE,
    compute_type: str = WHISPER_COMPUTE_TYPE,
) -> tuple[WhisperModel, float]:
    """Return cached WhisperModel instance and load time in seconds (0.0 if warm)."""
    key = (model_size, device, compute_type)
    if key in _model_cache:
        return _model_cache[key], 0.0

    t0 = time.perf_counter()
    logger.info(f"Loading Faster-Whisper model={model_size}, device={device}, compute_type={compute_type}")
    model = WhisperModel(model_size, device=device, compute_type=compute_type)
    load_sec = time.perf_counter() - t0
    _model_cache[key] = model
    logger.info(f"Faster-Whisper loaded in {load_sec:.2f}s")
    return model, load_sec


def transcribe_audio_detailed(
    audio_path: str,
    language: Optional[str] = None,
    model_size: str = WHISPER_MODEL_SIZE,
    device: str = WHISPER_DEVICE,
    compute_type: str = WHISPER_COMPUTE_TYPE,
) -> dict[str, Any]:
    """
    Transcribe audio and return full text, timestamped segments, detected language, and timings.
    If language is None or 'auto', Faster-Whisper performs automatic language detection.
    """
    path = Path(audio_path)
    if not path.exists():
        raise FileNotFoundError(f"Audio file not found: {audio_path}")
    if path.stat().st_size == 0:
        raise ValueError(f"Audio file is empty: {audio_path}")

    req_lang = (language or WHISPER_LANGUAGE or "auto").strip().lower()
    whisper_lang = None if req_lang in ("", "auto", "detect") else req_lang

    model, model_load_sec = get_whisper_model(model_size=model_size, device=device, compute_type=compute_type)

    t0 = time.perf_counter()
    segments_iter, info = model.transcribe(
        str(path),
        language=whisper_lang,
        beam_size=1,
        best_of=1,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500},
    )

    segments: list[dict[str, Any]] = []
    texts: list[str] = []
    for seg in segments_iter:
        txt = seg.text.strip()
        if not txt:
            continue
        segments.append(
            {
                "start": round(float(seg.start), 2),
                "end": round(float(seg.end), 2),
                "text": txt,
            }
        )
        texts.append(txt)

    transcribe_sec = time.perf_counter() - t0
    full_text = " ".join(texts).strip()
    detected_lang = getattr(info, "language", None) or (whisper_lang or "unknown")
    lang_prob = round(float(getattr(info, "language_probability", 0.0) or 0.0), 4)
    duration = round(float(getattr(info, "duration", 0.0) or 0.0), 2)

    logger.info(
        f"Transcribed {path.name}: duration={duration}s, lang={detected_lang} ({lang_prob}), "
        f"segments={len(segments)}, time={transcribe_sec:.2f}s"
    )
    return {
        "text": full_text,
        "segments": segments,
        "language": detected_lang,
        "language_probability": lang_prob,
        "duration": duration,
        "model_load_sec": round(model_load_sec, 3),
        "transcribe_sec": round(transcribe_sec, 3),
    }


def transcribe_audio(audio_path: str, language: Optional[str] = None) -> str:
    """Backward-compatible wrapper returning transcript text only."""
    return transcribe_audio_detailed(audio_path, language=language)["text"]
