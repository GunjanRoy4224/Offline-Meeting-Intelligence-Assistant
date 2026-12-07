"""
FastAPI main application (Phase 1 hardened).
Handles upload validation, job lifecycle, SQLite persistence, and static UI.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import app.config as cfg
from app.audio_validation import (
    get_extension,
    sanitize_filename,
    validate_audio_magic_bytes,
    validate_upload_metadata,
)
from app.auth import (
    authenticate_user,
    get_current_user,
    issue_session,
    logout_request,
    register_user,
    set_session_cookie,
    validate_security_config,
)
from app.config import (
    ALLOW_LOCAL_SYNC_FALLBACK,
    API_DESCRIPTION,
    API_HOST,
    API_PORT,
    API_RELOAD,
    API_TITLE,
    API_VERSION,
    CHUNK_SIZE,
    CORS_ORIGINS,
    DEBUG,
    MAX_UPLOAD_SIZE,
    OLLAMA_HOST,
    PRINT_CONFIG_ON_STARTUP,
    REDIS_URL,
    STALE_JOB_MINUTES,
    UPLOAD_DIR,
    print_config,
)
from app.db import (
    count_active_jobs_for_owner,
    delete_job as db_delete_job,
    find_existing_job_by_hash,
    get_connection,
    get_job,
    init_database,
    list_jobs as db_list_jobs,
    recover_stale_jobs,
    save_job,
    update_job,
)
from app.models import (
    AskQuestionRequest,
    AuthResponse,
    HealthCheckResponse,
    JobStatus,
    LoginRequest,
    RegisterRequest,
    ReviewUpdateRequest,
    StatusResponse,
    Task,
    UploadResponse,
    UserProfileResponse,
)
from app.rate_limit import client_ip_from_request, rate_limiter

logging.basicConfig(
    level=logging.DEBUG if DEBUG else logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    logger.info("Starting Offline Meeting Intelligence Assistant API")
    validate_security_config()
    init_database()
    recover_stale_jobs(STALE_JOB_MINUTES)
    if PRINT_CONFIG_ON_STARTUP:
        print_config()
    yield


app = FastAPI(
    title=API_TITLE,
    description=API_DESCRIPTION,
    version=API_VERSION,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["*"],
)


@app.middleware("http")
async def enforce_request_size_limit(request: Request, call_next):
    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" not in content_type:
        cl = request.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > cfg.MAX_JSON_BODY_BYTES:
            return JSONResponse(status_code=413, content={"detail": "Request payload too large"})
    return await call_next(request)

static_dir = Path(__file__).resolve().parent / "static"
static_dir.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.get("/", response_class=HTMLResponse, tags=["ui"])
async def serve_ui():
    index_file = static_dir / "index.html"
    if index_file.exists():
        return index_file.read_text(encoding="utf-8")
    return "<h1>UI Template not found</h1>"


async def save_upload_file(file: UploadFile, job_id: str) -> tuple[Path, str, str]:
    """Stream upload to disk, validate non-empty size & magic bytes, and compute SHA-256."""
    safe_name = sanitize_filename(file.filename)
    ext = get_extension(safe_name)
    file_path = UPLOAD_DIR / f"{job_id}_{safe_name}"
    written = 0
    header = b""
    hasher = hashlib.sha256()

    try:
        with open(file_path, "wb") as f:
            while chunk := await file.read(CHUNK_SIZE):
                if not header:
                    header = chunk[:16]
                written += len(chunk)
                if written > MAX_UPLOAD_SIZE:
                    raise HTTPException(
                        status_code=400,
                        detail=f"File too large. Max size: {MAX_UPLOAD_SIZE / (1024 * 1024):.0f} MB",
                    )
                hasher.update(chunk)
                f.write(chunk)

        if written == 0:
            raise HTTPException(status_code=400, detail="Uploaded audio file is empty (0 bytes).")

        if not validate_audio_magic_bytes(header, ext):
            raise HTTPException(
                status_code=400,
                detail=f"File content does not match audio format '{ext}'.",
            )

        return file_path, safe_name, hasher.hexdigest()
    except Exception:
        file_path.unlink(missing_ok=True)
        raise


def _check_sqlite() -> dict[str, Any]:
    try:
        with get_connection() as conn:
            conn.execute("SELECT 1").fetchone()
        return {"status": "ok"}
    except Exception as exc:
        return {"status": "unavailable", "error": str(exc)}


def _check_redis() -> dict[str, Any]:
    try:
        import redis

        client = redis.Redis.from_url(
            REDIS_URL,
            socket_connect_timeout=1.5,
            socket_timeout=1.5,
        )
        client.ping()
        return {"status": "ok"}
    except Exception as exc:
        return {"status": "unavailable", "error": str(exc)}


def _check_celery(redis_ok: bool) -> dict[str, Any]:
    if not redis_ok:
        return {"status": "unavailable", "workers": [], "error": "Redis unavailable"}
    try:
        from workers.celery_app import celery_app

        resp = celery_app.control.inspect(timeout=1.0).ping()
        if resp:
            return {"status": "ok", "workers": list(resp.keys())}
        return {"status": "unavailable", "workers": [], "error": "No active Celery workers"}
    except Exception as exc:
        return {"status": "unavailable", "workers": [], "error": str(exc)}


async def _check_ollama() -> dict[str, Any]:
    try:
        import httpx

        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.get(f"{OLLAMA_HOST.rstrip('/')}/api/tags")
        if resp.status_code == 200:
            return {"status": "ok"}
        return {"status": "degraded", "http_status": resp.status_code}
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}" if str(exc) else f"{type(exc).__name__}: Unable to reach Ollama server"
        return {"status": "unavailable", "error": detail}


@app.get("/health", response_model=HealthCheckResponse)
async def health_check():
    sqlite_status = _check_sqlite()
    redis_status = _check_redis()
    celery_status = _check_celery(redis_status["status"] == "ok")
    ollama_status = await _check_ollama()

    services = {
        "sqlite": sqlite_status,
        "redis": redis_status,
        "celery": celery_status,
        "ollama": ollama_status,
    }

    if sqlite_status["status"] == "unavailable":
        payload = HealthCheckResponse(status="unavailable", services=services)
        return JSONResponse(status_code=503, content=payload.model_dump(mode="json"))

    all_ok = all(svc.get("status") == "ok" for svc in services.values())
    overall_status = "ok" if all_ok else "degraded"
    return HealthCheckResponse(status=overall_status, services=services)


def _get_owned_job(job_id: str, owner_id: str) -> dict[str, Any]:
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Meeting not found")
    if job.get("owner_id") != owner_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this meeting")
    return job


@app.post("/auth/register", response_model=AuthResponse, status_code=201, tags=["auth"])
async def auth_register(payload: RegisterRequest, request: Request, response: Response):
    rate_limiter.check(
        "register",
        client_ip_from_request(request),
        cfg.RATE_LIMIT_REGISTER,
        cfg.RATE_LIMIT_WINDOW_SEC,
    )
    user = register_user(payload.username, payload.email, payload.password)
    token, expires_at = issue_session(user["user_id"])
    csrf_token = set_session_cookie(response, token)
    return AuthResponse(
        user=UserProfileResponse(
            user_id=user["user_id"],
            username=user["username"],
            email=user["email"],
            single_user_mode=cfg.SINGLE_USER_MODE,
        ),
        access_token=token,
        expires_at=expires_at,
        csrf_token=csrf_token,
    )


@app.post("/auth/login", response_model=AuthResponse, tags=["auth"])
async def auth_login(payload: LoginRequest, request: Request, response: Response):
    rate_limiter.check(
        "login",
        client_ip_from_request(request),
        cfg.RATE_LIMIT_LOGIN,
        cfg.RATE_LIMIT_WINDOW_SEC,
    )
    user = authenticate_user(payload.username, payload.password)
    token, expires_at = issue_session(user["user_id"])
    csrf_token = set_session_cookie(response, token)
    return AuthResponse(
        user=UserProfileResponse(
            user_id=user["user_id"],
            username=user["username"],
            email=user["email"],
            single_user_mode=cfg.SINGLE_USER_MODE,
        ),
        access_token=token,
        expires_at=expires_at,
        csrf_token=csrf_token,
    )


@app.post("/auth/logout", tags=["auth"])
async def auth_logout(request: Request, response: Response):
    logout_request(request, response)
    return {"status": "logged_out"}


@app.get("/auth/me", response_model=UserProfileResponse, tags=["auth"])
async def auth_me(current_user: dict[str, Any] = Depends(get_current_user)):
    return UserProfileResponse(
        user_id=current_user["user_id"],
        username=current_user["username"],
        email=current_user["email"],
        single_user_mode=bool(current_user.get("is_single_user", False)),
    )


@app.post("/upload", response_model=UploadResponse, status_code=202)
async def upload_audio(
    file: UploadFile = File(...),
    language: Optional[str] = Form(default=None),
    output_language: Optional[str] = Form(default=None),
    meeting_id: Optional[str] = Form(default=None),
    x_meeting_id: Optional[str] = Header(default=None, alias="X-Meeting-ID"),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    owner_id = current_user["user_id"]
    rate_limiter.check("upload", owner_id, cfg.RATE_LIMIT_UPLOAD, cfg.RATE_LIMIT_WINDOW_SEC)

    if count_active_jobs_for_owner(owner_id) >= cfg.MAX_ACTIVE_JOBS_PER_USER:
        raise HTTPException(
            status_code=429,
            detail="Too many active processing jobs for this account. Please wait for current jobs to finish.",
        )

    ok, err_msg = validate_upload_metadata(file.filename, file.content_type)
    if not ok:
        raise HTTPException(status_code=400, detail=err_msg)

    resolved_meeting_id = (x_meeting_id or meeting_id or "").strip() or None

    job_id = str(uuid.uuid4())
    file_path, safe_name, file_hash = await save_upload_file(file, job_id)

    # Deduplicate identical active/completed uploads strictly within the same owner
    existing = find_existing_job_by_hash(file_hash, owner_id=owner_id)
    if existing:
        file_path.unlink(missing_ok=True)
        return UploadResponse(
            job_id=existing["job_id"],
            status=JobStatus(existing["status"]),
            filename=existing["filename"],
            meeting_id=existing.get("meeting_id") or resolved_meeting_id,
            message="Identical audio already processed or in progress",
            duplicate_of=existing["job_id"],
        )

    save_job(
        job_id=job_id,
        filename=safe_name,
        task_id="pending",
        status=JobStatus.QUEUED.value,
        file_hash=file_hash,
        language=language,
        output_language=output_language,
        meeting_id=resolved_meeting_id,
        owner_id=owner_id,
    )

    try:
        from workers.tasks import process_audio_task

        task_result = process_audio_task.delay(
            str(file_path),
            job_id,
            language=language,
            output_language=output_language,
            owner_id=owner_id,
        )
        update_job(job_id, task_id=task_result.id)
    except Exception as exc:
        logger.error(f"[{job_id}] Failed to enqueue Celery task: {exc}")
        if ALLOW_LOCAL_SYNC_FALLBACK:
            from workers.tasks import run_audio_pipeline

            update_job(job_id, task_id="local-sync")
            run_audio_pipeline(
                str(file_path),
                job_id,
                language=language,
                output_language=output_language,
                owner_id=owner_id,
            )
            return UploadResponse(
                job_id=job_id,
                status=JobStatus.COMPLETED,
                filename=safe_name,
                meeting_id=resolved_meeting_id,
                message="Processed via local synchronous fallback",
            )

        update_job(
            job_id,
            status=JobStatus.FAILED.value,
            progress="failed",
            error=f"Task queue unavailable (Redis/Celery): {exc}",
        )
        file_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=503,
            detail="Background worker queue (Redis/Celery) is unavailable. Job marked failed.",
        )

    return UploadResponse(
        job_id=job_id,
        status=JobStatus.QUEUED,
        filename=safe_name,
        meeting_id=resolved_meeting_id,
        message="File queued for processing",
    )


def _safe_json_loads(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


@app.get("/status/{job_id}", response_model=StatusResponse)
async def get_status(
    job_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    job = _get_owned_job(job_id, current_user["user_id"])

    tasks = None
    raw_tasks = _safe_json_loads(job.get("tasks"), None)
    if isinstance(raw_tasks, list):
        tasks = [Task(**t) for t in raw_tasks]

    return StatusResponse(
        job_id=job_id,
        status=JobStatus(job["status"]),
        filename=job["filename"],
        meeting_id=job.get("meeting_id"),
        progress=job.get("progress"),
        language=job.get("language"),
        output_language=job.get("output_language"),
        audio_duration_sec=job.get("audio_duration_sec"),
        transcript=job.get("transcript"),
        segments=_safe_json_loads(job.get("segments_json"), None),
        tasks=tasks,
        summary=_safe_json_loads(job.get("summary_json"), None),
        minutes=_safe_json_loads(job.get("minutes_json"), None),
        decisions=_safe_json_loads(job.get("decisions_json"), None),
        timings=_safe_json_loads(job.get("timings_json"), None),
        warnings=_safe_json_loads(job.get("warnings_json"), None),
        user_edits=_safe_json_loads(job.get("user_edits_json"), None),
        error=job.get("error"),
        created_at=datetime.fromisoformat(job["created_at"]),
        completed_at=datetime.fromisoformat(job["completed_at"]) if job.get("completed_at") else None,
    )


@app.get("/jobs", tags=["jobs"])
async def list_jobs(
    limit: int = 20,
    meeting_id: Optional[str] = None,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    try:
        return db_list_jobs(
            limit=max(1, min(limit, 100)),
            meeting_id=meeting_id,
            owner_id=current_user["user_id"],
        )
    except Exception as exc:
        logger.error(f"Error listing jobs: {exc}")
        return []


@app.post("/meetings/{job_id}/ask", tags=["intelligence"])
async def ask_meeting_question(
    job_id: str,
    payload: AskQuestionRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    owner_id = current_user["user_id"]
    rate_limiter.check("ask", owner_id, cfg.RATE_LIMIT_ASK, cfg.RATE_LIMIT_WINDOW_SEC)
    job = _get_owned_job(job_id, owner_id)
    if job["status"] != JobStatus.COMPLETED.value:
        raise HTTPException(status_code=400, detail="Meeting processing is not completed yet")

    from workers.processors.intelligence_processor import answer_meeting_question_async

    try:
        return await answer_meeting_question_async(
            job_id=job_id,
            question=payload.question,
            output_language=payload.output_language,
            owner_id=owner_id,
        )
    except ConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.put("/meetings/{job_id}/review", tags=["intelligence"])
async def save_meeting_review(
    job_id: str,
    payload: ReviewUpdateRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    job = _get_owned_job(job_id, current_user["user_id"])

    existing_edits = _safe_json_loads(job.get("user_edits_json"), {})
    if payload.summary is not None:
        existing_edits["summary"] = payload.summary.model_dump(exclude_none=True)
    if payload.minutes is not None:
        existing_edits["minutes"] = payload.minutes.model_dump(exclude_none=True)
    if payload.tasks is not None:
        existing_edits["tasks"] = [t.model_dump() for t in payload.tasks]
    if payload.decisions is not None:
        existing_edits["decisions"] = [d.model_dump() for d in payload.decisions]

    update_job(job_id, user_edits_json=json.dumps(existing_edits, ensure_ascii=False))
    return {"status": "saved", "job_id": job_id, "user_edits": existing_edits}


@app.get("/meetings/{job_id}/export/{fmt}", tags=["export"])
async def export_meeting(
    job_id: str,
    fmt: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    job = _get_owned_job(job_id, current_user["user_id"])
    if job["status"] != JobStatus.COMPLETED.value:
        raise HTTPException(status_code=400, detail="Meeting processing is not completed yet")

    from app.exporters import (
        export_complete_json,
        export_minutes_markdown,
        export_minutes_pdf,
        export_tasks_csv,
    )

    fmt_lower = fmt.lower()
    base_name = sanitize_filename(job.get("filename", job_id)).rsplit(".", 1)[0]
    if fmt_lower == "pdf":
        data = export_minutes_pdf(job)
        return Response(
            content=data,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{base_name}_minutes.pdf"'},
        )
    if fmt_lower in ("md", "markdown", "txt"):
        text = export_minutes_markdown(job)
        ext = "txt" if fmt_lower == "txt" else "md"
        return Response(
            content=text.encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{base_name}_minutes.{ext}"'},
        )
    if fmt_lower == "csv":
        csv_text = export_tasks_csv(job)
        return Response(
            content=csv_text.encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{base_name}_tasks.csv"'},
        )
    if fmt_lower == "json":
        json_text = export_complete_json(job)
        return Response(
            content=json_text.encode("utf-8"),
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{base_name}_complete.json"'},
        )
    raise HTTPException(status_code=400, detail="Unsupported export format. Use: pdf, md, txt, csv, json")


@app.delete("/meetings/{job_id}", tags=["jobs"])
async def delete_meeting(
    job_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    owner_id = current_user["user_id"]
    _get_owned_job(job_id, owner_id)
    deleted = db_delete_job(job_id, owner_id=owner_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Meeting not found")
    for p in UPLOAD_DIR.glob(f"{job_id}_*"):
        p.unlink(missing_ok=True)
    return {"status": "deleted", "job_id": job_id}


@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(Exception)
async def general_exception_handler(request, exc: Exception):
    logger.error(f"Unhandled exception: {exc}", exc_info=True)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host=API_HOST, port=API_PORT, reload=API_RELOAD, log_level="info")
