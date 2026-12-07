"""
Authentication, Argon2id password hashing, HMAC-signed session tokens,
brute-force lockout protection, and single-user fallback support.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlparse

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError, InvalidHashError
from fastapi import HTTPException, Request, Response

import app.config as cfg
from app import db

logger = logging.getLogger(__name__)

_PASSWORD_HASHER = PasswordHasher()
_EPHEMERAL_DEV_SECRET: Optional[str] = None


def validate_security_config() -> None:
    """Require a persistent, strong SESSION_SECRET_KEY in multi-user mode."""
    if cfg.SINGLE_USER_MODE:
        return
    secret = (cfg.SESSION_SECRET_KEY or "").strip()
    if len(secret) < cfg.MIN_SESSION_SECRET_LENGTH:
        raise RuntimeError(
            f"SESSION_SECRET_KEY must be configured with at least {cfg.MIN_SESSION_SECRET_LENGTH} "
            "characters when SINGLE_USER_MODE=False. Generate one with: "
            'python -c "import secrets; print(secrets.token_urlsafe(48))"'
        )


def _get_signing_key() -> bytes:
    global _EPHEMERAL_DEV_SECRET
    if not cfg.SINGLE_USER_MODE:
        validate_security_config()
        return cfg.SESSION_SECRET_KEY.strip().encode("utf-8")

    configured = (cfg.SESSION_SECRET_KEY or "").strip()
    if configured:
        return configured.encode("utf-8")
    if _EPHEMERAL_DEV_SECRET is None:
        _EPHEMERAL_DEV_SECRET = secrets.token_urlsafe(48)
    return _EPHEMERAL_DEV_SECRET.encode("utf-8")


def hash_password(password: str) -> str:
    return _PASSWORD_HASHER.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _PASSWORD_HASHER.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def _sign_session_id(session_id: str, nonce: str) -> str:
    payload = f"{session_id}.{nonce}"
    sig = hmac.new(_get_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_token_signature(token: str) -> bool:
    parts = token.split(".")
    if len(parts) != 3:
        return False
    session_id, nonce, provided_sig = parts
    if not session_id or not nonce or not provided_sig:
        return False
    payload = f"{session_id}.{nonce}"
    expected_sig = hmac.new(_get_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected_sig, provided_sig)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def register_user(username: str, email: str, password: str) -> dict[str, Any]:
    if db.get_user_by_username(username):
        raise HTTPException(status_code=409, detail="Username is already registered")
    if db.get_user_by_email(email):
        raise HTTPException(status_code=409, detail="Email is already registered")

    user_id = str(uuid.uuid4())
    pw_hash = hash_password(password)
    return db.create_user(user_id=user_id, username=username.strip(), email=email.strip().lower(), password_hash=pw_hash)


def authenticate_user(username: str, password: str) -> dict[str, Any]:
    user = db.get_user_by_username(username)
    if not user or not user.get("is_active"):
        raise HTTPException(status_code=401, detail="Invalid username or password")

    now = datetime.now(timezone.utc)
    locked_until_str = user.get("locked_until")
    if locked_until_str:
        try:
            locked_until = datetime.fromisoformat(locked_until_str)
            if locked_until.tzinfo is None:
                locked_until = locked_until.replace(tzinfo=timezone.utc)
            if locked_until > now:
                raise HTTPException(
                    status_code=429,
                    detail="Account temporarily locked due to too many failed login attempts.",
                )
        except ValueError:
            pass

    if not verify_password(password, user["password_hash"]):
        attempts = int(user.get("failed_login_attempts") or 0) + 1
        lock_until = None
        if attempts >= cfg.LOGIN_MAX_ATTEMPTS:
            lock_until = (now + timedelta(minutes=cfg.LOGIN_LOCKOUT_MINUTES)).isoformat()
            db.update_user_login_state(user["user_id"], attempts, lock_until)
            raise HTTPException(
                status_code=429,
                detail="Account temporarily locked due to too many failed login attempts.",
            )
        db.update_user_login_state(user["user_id"], attempts, None)
        raise HTTPException(status_code=401, detail="Invalid username or password")

    if user.get("failed_login_attempts") or locked_until_str:
        db.update_user_login_state(user["user_id"], 0, None)
    return user


def issue_session(user_id: str) -> tuple[str, datetime]:
    session_id = str(uuid.uuid4())
    nonce = secrets.token_urlsafe(24)
    token = _sign_session_id(session_id, nonce)
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=cfg.SESSION_TTL_MINUTES)
    db.create_session(
        session_id=session_id,
        user_id=user_id,
        token_hash=_hash_token(token),
        expires_at=expires_at.isoformat(),
    )
    return token, expires_at


def generate_csrf_token(session_id: Optional[str] = None) -> str:
    """Generate a CSRF token cryptographically bound to session_id via HMAC-SHA256."""
    nonce = secrets.token_urlsafe(24)
    sid = session_id or "anon"
    msg = f"csrf:{sid}:{nonce}".encode("utf-8")
    sig = hmac.new(_get_signing_key(), msg, hashlib.sha256).hexdigest()
    return f"{nonce}.{sig}"


def verify_csrf_token_for_session(csrf_token: str, session_id: str) -> bool:
    parts = csrf_token.split(".")
    if len(parts) != 2:
        return False
    nonce, provided_sig = parts
    if not nonce or not provided_sig:
        return False
    msg = f"csrf:{session_id}:{nonce}".encode("utf-8")
    expected_sig = hmac.new(_get_signing_key(), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected_sig, provided_sig)


def set_session_cookie(response: Response, token: str, csrf_token: Optional[str] = None) -> str:
    session_id = token.split(".")[0] if "." in token else None
    csrf = csrf_token or generate_csrf_token(session_id=session_id)
    response.set_cookie(
        key=cfg.COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=cfg.COOKIE_SECURE,
        max_age=cfg.SESSION_TTL_MINUTES * 60,
        path="/",
    )
    response.set_cookie(
        key=cfg.CSRF_COOKIE_NAME,
        value=csrf,
        httponly=False,
        samesite="lax",
        secure=cfg.COOKIE_SECURE,
        max_age=cfg.SESSION_TTL_MINUTES * 60,
        path="/",
    )
    return csrf


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=cfg.COOKIE_NAME, path="/")
    response.delete_cookie(key=cfg.CSRF_COOKIE_NAME, path="/")


def _is_bearer_authenticated(request: Request) -> bool:
    auth_header = request.headers.get("Authorization", "").strip()
    return auth_header.lower().startswith("bearer ") and len(auth_header) > 7


def _validate_same_origin(request: Request) -> None:
    host_header = (request.headers.get("host") or "").strip().lower()
    allowed_netlocs = {host_header} if host_header else set()
    for origin in cfg.CORS_ORIGINS:
        parsed = urlparse(origin)
        if parsed.netloc:
            allowed_netlocs.add(parsed.netloc.lower())

    origin_hdr = (request.headers.get("origin") or "").strip()
    if origin_hdr:
        if origin_hdr == "null" or urlparse(origin_hdr).netloc.lower() not in allowed_netlocs:
            raise HTTPException(status_code=403, detail="Cross-origin request blocked by CSRF protection")
        return

    referer_hdr = (request.headers.get("referer") or "").strip()
    if referer_hdr:
        if urlparse(referer_hdr).netloc.lower() not in allowed_netlocs:
            raise HTTPException(status_code=403, detail="Cross-origin Referer blocked by CSRF protection")


def verify_csrf_for_request(request: Request) -> None:
    """Enforce CSRF double-submit + Origin validation for cookie-authenticated mutations."""
    if cfg.SINGLE_USER_MODE:
        return
    if request.method.upper() not in {"POST", "PUT", "PATCH", "DELETE"}:
        return
    if _is_bearer_authenticated(request):
        return
    if not request.cookies.get(cfg.COOKIE_NAME):
        return

    _validate_same_origin(request)
    session_cookie = (request.cookies.get(cfg.COOKIE_NAME) or "").strip()
    session_id = session_cookie.split(".")[0] if "." in session_cookie else ""
    cookie_csrf = (request.cookies.get(cfg.CSRF_COOKIE_NAME) or "").strip()
    header_csrf = (request.headers.get("X-CSRF-Token") or "").strip()
    if (
        not session_id
        or not cookie_csrf
        or not header_csrf
        or not hmac.compare_digest(cookie_csrf, header_csrf)
        or not verify_csrf_token_for_session(header_csrf, session_id)
    ):
        raise HTTPException(status_code=403, detail="Missing or invalid CSRF token")


def extract_token_from_request(request: Request) -> Optional[str]:
    auth_header = request.headers.get("Authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        tok = auth_header[7:].strip()
        if tok:
            return tok
    cookie_tok = request.cookies.get(cfg.COOKIE_NAME)
    if cookie_tok:
        return cookie_tok.strip()
    return None


def get_current_user(request: Request) -> dict[str, Any]:
    if cfg.SINGLE_USER_MODE:
        return {
            "user_id": cfg.LOCAL_DEFAULT_USER_ID,
            "username": "local-user",
            "email": "local@localhost",
            "is_single_user": True,
        }

    token = extract_token_from_request(request)
    if not token or not _verify_token_signature(token):
        raise HTTPException(status_code=401, detail="Authentication required")

    session = db.get_session_with_user(_hash_token(token))
    if not session or session.get("revoked") or not session.get("is_active"):
        raise HTTPException(status_code=401, detail="Invalid or revoked session")

    try:
        expires_at = datetime.fromisoformat(session["expires_at"])
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid session expiration")

    if expires_at <= datetime.now(timezone.utc):
        db.revoke_session(_hash_token(token))
        raise HTTPException(status_code=401, detail="Session expired")

    verify_csrf_for_request(request)

    return {
        "user_id": session["user_id"],
        "username": session["username"],
        "email": session["email"],
        "is_single_user": False,
    }


def logout_request(request: Request, response: Response) -> None:
    verify_csrf_for_request(request)
    token = extract_token_from_request(request)
    if token:
        db.revoke_session(_hash_token(token))
    clear_session_cookie(response)
