"""
Phase 2B regression tests:
1. Offline frontend assets (no external CDNs, local CSS & icons, all classes/icons covered).
2. Unicode PDF export (English, Hindi, mixed, Devanagari names/punctuation, multi-page,
   empty/malformed fields, missing font error).
"""

from __future__ import annotations

import json
import re
import sys
import zlib
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.config as cfg  # noqa: E402
import app.db as db  # noqa: E402
import app.exporters as exporters  # noqa: E402
from app.main import app  # noqa: E402


def _decompress_pdf_streams(pdf_bytes: bytes) -> list[bytes]:
    streams = []
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, re.DOTALL):
        raw = match.group(1)
        try:
            streams.append(zlib.decompress(raw))
        except Exception:
            streams.append(raw)
    return streams


def _extract_tounicode_chars(pdf_bytes: bytes) -> set[str]:
    """Extract mapped Unicode characters from embedded PDF ToUnicode CMap streams."""
    chars: set[str] = set()
    for stream in _decompress_pdf_streams(pdf_bytes):
        text = stream.decode("latin-1", errors="ignore")
        if "beginbfchar" not in text and "beginbfrange" not in text:
            continue
        for m in re.finditer(r"<[0-9A-Fa-f]+>\s*<([0-9A-Fa-f]+)>", text):
            hex_val = m.group(1)
            if len(hex_val) % 4 == 0:
                try:
                    chars.add(bytes.fromhex(hex_val).decode("utf-16-be"))
                except Exception:
                    pass
    return chars


@pytest.fixture
def isolated_db(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "phase2b_test.db"
    monkeypatch.setattr(config_mod := cfg, "DATABASE_FILE", db_file)
    assert config_mod.DATABASE_FILE == db_file
    monkeypatch.setattr(cfg, "SINGLE_USER_MODE", True)
    from app.rate_limit import rate_limiter
    rate_limiter.reset()
    db.init_database()
    return db_file


# ---------------------------------------------------------------------------
# 1. Offline Frontend Regression Tests
# ---------------------------------------------------------------------------

def test_index_html_has_no_external_urls():
    html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    assert "http://" not in html
    assert "https://" not in html
    assert "cdn.tailwindcss.com" not in html
    assert "cdnjs.cloudflare.com" not in html
    assert "fonts.googleapis.com" not in html
    assert 'href="/static/css/app.css"' in html
    assert 'href="/static/css/icons.css"' in html


def test_local_frontend_assets_served(isolated_db):
    client = TestClient(app)
    r_index = client.get("/")
    assert r_index.status_code == 200
    assert "Offline Meeting Intelligence Assistant" in r_index.text

    r_app_css = client.get("/static/css/app.css")
    assert r_app_css.status_code == 200
    assert "text/css" in r_app_css.headers["content-type"]
    assert ".glass-panel" in r_app_css.text

    r_icons_css = client.get("/static/css/icons.css")
    assert r_icons_css.status_code == 200
    assert "text/css" in r_icons_css.headers["content-type"]
    assert ".fa-cloud-upload-alt" in r_icons_css.text


def test_all_index_icons_and_classes_exist_locally():
    html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    app_css = (ROOT / "app" / "static" / "css" / "app.css").read_text(encoding="utf-8")
    icons_css = (ROOT / "app" / "static" / "css" / "icons.css").read_text(encoding="utf-8")

    # Every fa-* icon used in index.html must be defined in icons.css
    fa_icons = set(re.findall(r"fa-[a-z0-9-]+", html))
    for icon in fa_icons:
        assert f".{icon}" in icons_css, f"Missing icon rule for .{icon} in icons.css"

    # Every static utility class in index.html must be defined in app.css
    ignored = {"fas", "tab-btn", "active"} | fa_icons
    static_classes = set()
    for m in re.findall(r'class="([^"]+)"', html):
        for tok in m.split():
            if "$" not in tok and "{" not in tok and tok not in ignored:
                static_classes.add(tok)

    for cls in static_classes:
        css_cls = (
            cls.replace(".", r"\.")
            .replace(":", r"\:")
            .replace("/", r"\/")
            .replace("[", r"\[")
            .replace("]", r"\]")
        )
        escaped = re.escape(css_cls)
        assert re.search(rf"\.{escaped}(?=[\s:{{,])", app_css), (
            f"Missing CSS rule for .{cls} in app.css"
        )


def test_app_serves_ui_without_external_network(isolated_db):
    client = TestClient(app)
    with patch("httpx.AsyncClient.get", side_effect=OSError("Network disabled")):
        assert client.get("/").status_code == 200
        assert client.get("/jobs").status_code == 200
        assert client.get("/health").status_code == 200


# ---------------------------------------------------------------------------
# 2. Unicode PDF Export Regression Tests
# ---------------------------------------------------------------------------

def test_pdf_english_only_export():
    job = {
        "job_id": "en-1",
        "filename": "weekly_sync.wav",
        "language": "en",
        "output_language": "English",
        "summary_json": json.dumps({"executive_summary": "Reviewed Q4 milestones and CI pipeline."}),
        "minutes_json": json.dumps({
            "meeting_title": "Weekly Engineering Sync",
            "attendees": ["Alice", "Bob"],
            "key_discussion_points": ["Finalized release checklist."],
            "unresolved_matters": ["Confirm staging window."],
        }),
        "decisions_json": json.dumps([{"decision": "Ship v1.2 on Friday", "decision_maker": "Alice", "status": "approved"}]),
        "tasks": json.dumps([{"assignee": "Bob", "task": "Run smoke tests", "deadline": "2026-12-08", "status": "pending"}]),
    }
    pdf_bytes = exporters.export_minutes_pdf(job)
    assert pdf_bytes.startswith(b"%PDF-")
    assert b"NotoSans" in pdf_bytes
    chars = _extract_tounicode_chars(pdf_bytes)
    assert "W" in chars and "S" in chars


def test_pdf_hindi_only_export():
    job = {
        "job_id": "hi-1",
        "filename": "hindi_meeting.wav",
        "language": "hi",
        "output_language": "Hindi",
        "summary_json": json.dumps({"executive_summary": "आज की बैठक में परियोजना प्रगति की समीक्षा की गई।"}),
        "minutes_json": json.dumps({
            "meeting_title": "परियोजना समीक्षा बैठक",
            "attendees": ["राहुल शर्मा", "प्रिया वर्मा"],
            "key_discussion_points": ["समयसीमा और गुणवत्ता मानकों पर चर्चा हुई।"],
            "unresolved_matters": ["अगली बैठक की तिथि तय करनी है।"],
        }),
        "decisions_json": json.dumps([{"decision": "रिपोर्ट शुक्रवार तक जमा होगी।", "decision_maker": "राहुल शर्मा", "status": "approved"}]),
        "tasks": json.dumps([{"assignee": "प्रिया वर्मा", "task": "दस्तावेज़ अपडेट करें", "deadline": "शुक्रवार", "status": "pending"}]),
    }
    pdf_bytes = exporters.export_minutes_pdf(job)
    assert pdf_bytes.startswith(b"%PDF-")
    assert b"NotoSansDevanagari" in pdf_bytes
    chars = _extract_tounicode_chars(pdf_bytes)
    assert any("\u0900" <= c <= "\u097f" for c in chars), "Devanagari glyphs must be mapped in PDF"
    assert "\u0964" in chars  # Devanagari danda '।'


def test_pdf_mixed_hindi_english_export():
    job = {
        "job_id": "mix-1",
        "filename": "roadmap.wav",
        "language": "hi",
        "output_language": "Hindi",
        "summary_json": json.dumps({"executive_summary": "Phase 2B और API सुरक्षा की समीक्षा पूरी हुई।"}),
        "minutes_json": json.dumps({
            "meeting_title": "Q3 Roadmap समीक्षा बैठक",
            "attendees": ["Alice", "राहुल शर्मा"],
            "key_discussion_points": ["FastAPI और Celery Worker स्थिति की जांच।"],
        }),
        "decisions_json": json.dumps([{"decision": "Noto Sans फ़ॉन्ट उपयोग करें", "decision_maker": "Alice", "status": "approved"}]),
        "tasks": json.dumps([{"assignee": "राहुल शर्मा", "task": "Deploy checklist तैयार करें", "deadline": "2026-12-12", "status": "pending"}]),
    }
    pdf_bytes = exporters.export_minutes_pdf(job)
    assert b"NotoSans" in pdf_bytes
    assert b"NotoSansDevanagari" in pdf_bytes
    chars = _extract_tounicode_chars(pdf_bytes)
    assert any("A" <= c <= "Z" for c in chars)
    assert any("\u0900" <= c <= "\u097f" for c in chars)


def test_pdf_devanagari_names_and_punctuation():
    job = {
        "job_id": "dev-punct",
        "filename": "names.wav",
        "minutes_json": json.dumps({
            "meeting_title": "नाम और विराम चिह्न परीक्षण — १२३",
            "attendees": ["अमित कुमार", "सुनीता देवी"],
            "key_discussion_points": ["संपर्क: २०२६-१२-०६, प्रगति १००%।"],
        }),
    }
    pdf_bytes = exporters.export_minutes_pdf(job)
    chars = _extract_tounicode_chars(pdf_bytes)
    assert "\u0964" in chars  # danda ।
    assert "\u0967" in chars  # Devanagari digit १


def test_pdf_long_multipage_minutes():
    long_points = [
        f"बिंदु {i}: परियोजना के इस चरण में प्रदर्शन, परीक्षण और प्रलेखन पर विस्तृत चर्चा की गई।"
        for i in range(1, 45)
    ]
    job = {
        "job_id": "multi-1",
        "filename": "long_meeting.wav",
        "minutes_json": json.dumps({
            "meeting_title": "विस्तृत वार्षिक योजना बैठक",
            "key_discussion_points": long_points,
        }),
    }
    pdf_bytes = exporters.export_minutes_pdf(job)
    page_count = pdf_bytes.count(b"/Type /Page\n")
    assert page_count >= 2, f"Expected multi-page PDF, got {page_count} page(s)"


def test_pdf_empty_and_malformed_optional_fields():
    job = {
        "job_id": "malformed-1",
        "filename": None,
        "summary_json": "{not-valid-json",
        "minutes_json": None,
        "decisions_json": "",
        "tasks": "corrupt[json",
    }
    pdf_bytes = exporters.export_minutes_pdf(job)
    assert pdf_bytes.startswith(b"%PDF-")


def test_pdf_missing_font_raises_explicit_error(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(exporters, "FONTS_DIR", tmp_path)
    job = {"job_id": "missing-font", "filename": "a.wav"}
    with pytest.raises(FileNotFoundError, match="Required Unicode PDF font file\\(s\\) missing"):
        exporters.export_minutes_pdf(job)
