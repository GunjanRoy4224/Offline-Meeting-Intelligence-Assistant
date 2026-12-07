"""
Local meeting export generators: PDF (fpdf2), Markdown, CSV, and JSON.
Applies user-confirmed edits (if any) without altering the original transcript.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any

from fpdf import FPDF

FONTS_DIR = Path(__file__).resolve().parent / "assets" / "fonts"
_REQUIRED_FONT_FILES = (
    "NotoSans-Regular.ttf",
    "NotoSans-Bold.ttf",
    "NotoSansDevanagari-Regular.ttf",
    "NotoSansDevanagari-Bold.ttf",
)


def _load_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return json.loads(raw)
        except Exception:
            return default
    return default


def build_effective_meeting_payload(job: dict[str, Any]) -> dict[str, Any]:
    """Merge user review edits over AI-generated results while keeping original transcript intact."""
    edits = _load_json(job.get("user_edits_json"), {})
    summary = edits.get("summary") or _load_json(job.get("summary_json"), {})
    minutes = edits.get("minutes") or _load_json(job.get("minutes_json"), {})
    tasks = edits.get("tasks") if edits.get("tasks") is not None else _load_json(job.get("tasks"), [])
    decisions = edits.get("decisions") if edits.get("decisions") is not None else _load_json(job.get("decisions_json"), [])

    return {
        "job_id": job.get("job_id"),
        "filename": job.get("filename"),
        "status": job.get("status"),
        "language": job.get("language"),
        "output_language": job.get("output_language"),
        "audio_duration_sec": job.get("audio_duration_sec"),
        "created_at": job.get("created_at"),
        "completed_at": job.get("completed_at"),
        "has_user_edits": bool(edits),
        "transcript": job.get("transcript") or "",
        "segments": _load_json(job.get("segments_json"), []),
        "summary": summary,
        "minutes": minutes,
        "decisions": decisions,
        "tasks": tasks,
        "timings": _load_json(job.get("timings_json"), {}),
        "warnings": _load_json(job.get("warnings_json"), []),
    }


def export_minutes_markdown(job: dict[str, Any]) -> str:
    data = build_effective_meeting_payload(job)
    minutes = data["minutes"] or {}
    summary = data["summary"] or {}
    title = minutes.get("meeting_title") or data["filename"] or "Meeting Minutes"

    lines = [
        f"# {title}",
        "",
        f"- **Meeting ID:** `{data['job_id']}`",
        f"- **Language:** {data.get('language') or 'Unknown'} (Output: {data.get('output_language') or 'Same'})",
        f"- **Date/Time (from transcript):** {minutes.get('date_time', 'Unknown')}",
        f"- **Attendees:** {', '.join(minutes.get('attendees', [])) or 'Not explicitly identified'}",
        f"- **Review Status:** {'User-Edited' if data['has_user_edits'] else 'AI-Generated'}",
        "",
        "## Executive Summary",
        summary.get("executive_summary") or summary.get("overview") or "N/A",
        "",
        "## Main Discussion Points",
    ]
    for pt in minutes.get("key_discussion_points") or summary.get("main_discussion_points") or ["None recorded."]:
        lines.append(f"- {pt}")

    lines.extend(["", "## Decisions"])
    decisions = data["decisions"] or []
    if not decisions:
        lines.append("- No explicit decisions recorded.")
    else:
        for d in decisions:
            lines.append(
                f"- **{d.get('decision', '')}** (Decision maker: {d.get('decision_maker', 'Unknown')}, "
                f"Status: {d.get('status', 'pending_review')})"
            )
            if d.get("evidence"):
                lines.append(f"  - *Evidence:* \"{d['evidence']}\"")

    lines.extend(["", "## Action Items", "| Assignee | Task | Deadline | Status | Evidence |", "|---|---|---|---|---|"])
    tasks = data["tasks"] or []
    if not tasks:
        lines.append("| - | No action items extracted | - | - | - |")
    else:
        for t in tasks:
            ev = str(t.get("evidence", "")).replace("|", "/")
            lines.append(
                f"| {t.get('assignee', 'Unassigned')} | {t.get('task', '')} | {t.get('deadline', 'TBD')} | "
                f"{t.get('status', 'pending')} | {ev} |"
            )

    lines.extend(["", "## Unresolved Matters"])
    for u in minutes.get("unresolved_matters") or summary.get("unresolved_questions") or ["None."]:
        lines.append(f"- {u}")

    return "\n".join(lines) + "\n"


def _register_unicode_fonts(pdf: FPDF) -> None:
    """Register bundled Noto Sans and Noto Sans Devanagari fonts for Unicode PDF output."""
    missing = [name for name in _REQUIRED_FONT_FILES if not (FONTS_DIR / name).is_file()]
    if missing:
        raise FileNotFoundError(
            f"Required Unicode PDF font file(s) missing in {FONTS_DIR}: {', '.join(missing)}"
        )

    pdf.add_font("NotoSans", "", str(FONTS_DIR / "NotoSans-Regular.ttf"))
    pdf.add_font("NotoSans", "B", str(FONTS_DIR / "NotoSans-Bold.ttf"))
    pdf.add_font("NotoSansDevanagari", "", str(FONTS_DIR / "NotoSansDevanagari-Regular.ttf"))
    pdf.add_font("NotoSansDevanagari", "B", str(FONTS_DIR / "NotoSansDevanagari-Bold.ttf"))
    pdf.set_fallback_fonts(["NotoSansDevanagari"])


def export_minutes_pdf(job: dict[str, Any]) -> bytes:
    md_text = export_minutes_markdown(job)
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    _register_unicode_fonts(pdf)
    pdf.add_page()
    pdf.set_font("NotoSans", size=11)
    usable_w = pdf.w - pdf.l_margin - pdf.r_margin

    for line in md_text.splitlines():
        pdf.set_x(pdf.l_margin)
        if line.startswith("# "):
            pdf.set_font("NotoSans", "B", 16)
            pdf.multi_cell(usable_w, 8, line[2:])
            pdf.ln(2)
            pdf.set_font("NotoSans", size=11)
        elif line.startswith("## "):
            pdf.ln(2)
            pdf.set_font("NotoSans", "B", 13)
            pdf.multi_cell(usable_w, 7, line[3:])
            pdf.set_font("NotoSans", size=10.5)
        else:
            pdf.multi_cell(usable_w, 6, line if line.strip() else " ")

    return bytes(pdf.output())


def export_tasks_csv(job: dict[str, Any]) -> str:
    data = build_effective_meeting_payload(job)
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf,
        fieldnames=["assignee", "task", "deadline", "status", "decision_maker", "confidence", "timestamp_start", "evidence"],
    )
    writer.writeheader()
    for t in data["tasks"] or []:
        writer.writerow(
            {
                "assignee": t.get("assignee", "Unassigned"),
                "task": t.get("task", ""),
                "deadline": t.get("deadline", "TBD"),
                "status": t.get("status", "pending"),
                "decision_maker": t.get("decision_maker", "Unknown"),
                "confidence": t.get("confidence", 0.5),
                "timestamp_start": t.get("timestamp_start", ""),
                "evidence": t.get("evidence", ""),
            }
        )
    return buf.getvalue()


def export_complete_json(job: dict[str, Any]) -> str:
    return json.dumps(build_effective_meeting_payload(job), indent=2, ensure_ascii=False)
