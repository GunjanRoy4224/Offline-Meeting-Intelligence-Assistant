"""
Audio upload validation: filename sanitization, extension + MIME + magic-byte checks.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from app.config import ALLOWED_AUDIO_EXTENSIONS, ALLOWED_AUDIO_FORMATS


def sanitize_filename(filename: Optional[str]) -> str:
    raw = Path(filename or "recording.webm").name
    cleaned = re.sub(r"[^\w.\-]", "_", raw).strip("._")
    return cleaned or "recording.webm"


def get_extension(filename: Optional[str]) -> str:
    return Path(filename or "").suffix.lower()


def validate_upload_metadata(filename: Optional[str], content_type: Optional[str]) -> tuple[bool, str]:
    ext = get_extension(filename)
    if ext not in ALLOWED_AUDIO_EXTENSIONS:
        return False, f"Unsupported file extension '{ext or 'none'}'. Allowed: {', '.join(sorted(ALLOWED_AUDIO_EXTENSIONS))}"
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct and ct not in ALLOWED_AUDIO_FORMATS and ct != "application/octet-stream":
        return False, f"Unsupported audio MIME type '{ct}'."
    return True, ""


def validate_audio_magic_bytes(header: bytes, ext: str) -> bool:
    """Verify container/codec magic bytes match the claimed audio extension."""
    if not header or len(header) < 4:
        return False
    ext = ext.lower()
    if ext == ".wav":
        return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE"
    if ext == ".mp3":
        if header[:3] == b"ID3":
            return True
        return header[0] == 0xFF and (header[1] & 0xE0) == 0xE0
    if ext == ".ogg":
        return header[:4] == b"OggS"
    if ext == ".flac":
        return header[:4] == b"fLaC"
    if ext == ".m4a":
        return len(header) >= 8 and header[4:8] == b"ftyp"
    if ext == ".webm":
        return header[:4] == b"\x1a\x45\xdf\xa3"
    return False
