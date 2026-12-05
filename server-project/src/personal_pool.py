"""Local accounts, sessions and per-role champion pool storage."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import draft_suggestions

ROOT = Path(__file__).resolve().parents[1]
DATABASE = ROOT / "data" / "personal_pools.sqlite3"
SESSION_COOKIE = "draftsync_session"
SESSION_SECONDS = 7 * 24 * 60 * 60
AUTH_WINDOW_SECONDS = 600
AUTH_ATTEMPT_LIMIT = 20
SCRYPT_N = 1 << 14
SCRYPT_P = 5


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    DATABASE.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DATABASE, timeout=10)
    try:
        if os.name != "nt":
            os.chmod(DATABASE, 0o600)
        db.executescript("""
            CREATE TABLE IF NOT EXISTS local_accounts (
                subject TEXT PRIMARY KEY, username TEXT NOT NULL, username_key TEXT NOT NULL UNIQUE,
                salt BLOB NOT NULL, password_hash BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS local_sessions (
                digest TEXT PRIMARY KEY, subject TEXT NOT NULL, expires INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS auth_attempts (
                address TEXT NOT NULL, attempted_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS auth_attempts_address_time ON auth_attempts(address, attempted_at);
            CREATE TABLE IF NOT EXISTS champion_pools (
                subject TEXT NOT NULL, role TEXT NOT NULL, champion TEXT NOT NULL,
                PRIMARY KEY (subject, role, champion)
            );
        """)
        with db:
            yield db
    finally:
        db.close()


def require_origin(request: Request) -> None:
    if request.headers.get("origin") != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "Invalid request origin")


def limit_auth_attempts(request: Request) -> None:
    if request.client is None:
        raise HTTPException(400, "Client address unavailable")
    now = int(time.time())
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM auth_attempts WHERE attempted_at <= ?", (now - AUTH_WINDOW_SECONDS,))
        rows = db.execute(
            "SELECT count(*), min(attempted_at) FROM auth_attempts WHERE address = ?",
            (request.client.host,),
        ).fetchone()
        if rows[0] >= AUTH_ATTEMPT_LIMIT:
            retry = max(1, rows[1] + AUTH_WINDOW_SECONDS - now)
            raise HTTPException(429, "Too many sign-in or registration attempts; try again later",
                                headers={"Retry-After": str(retry)})
        db.execute("INSERT INTO auth_attempts VALUES (?, ?)", (request.client.host, now))


def username_key(username: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,32}", username):
        raise HTTPException(400, "Username must be 3-32 letters, numbers, underscores or hyphens")
    return username.lower()


def password_hash(password: str, salt: bytes) -> bytes:
    if not 8 <= len(password) <= 128:
        raise HTTPException(400, "Password must be 8-128 characters")
    try:
        encoded = password.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise HTTPException(400, "Password contains invalid characters") from exc
    return hashlib.scrypt(encoded, salt=salt, n=SCRYPT_N, r=8, p=SCRYPT_P, dklen=32)


def session_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _session(db: sqlite3.Connection, request: Request, subject: str, name: str) -> JSONResponse:
    token = secrets.token_urlsafe(32)
    db.execute("DELETE FROM local_sessions WHERE expires <= ?", (int(time.time()),))
    old = request.cookies.get(SESSION_COOKIE)
    if old:
        db.execute("DELETE FROM local_sessions WHERE digest = ?", (session_digest(old),))
    db.execute("INSERT INTO local_sessions VALUES (?, ?, ?)",
               (session_digest(token), subject, int(time.time()) + SESSION_SECONDS))
    response = JSONResponse({"user": {"name": name}})
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_SECONDS, httponly=True,
                        samesite="lax", secure=request.url.scheme == "https", path="/")
    return response


def register(request: Request, username: str, password: str) -> JSONResponse:
    require_origin(request)
    limit_auth_attempts(request)
    key = username_key(username)
    salt = secrets.token_bytes(16)
    hashed = password_hash(password, salt)
    subject = "local:" + secrets.token_urlsafe(24)
    try:
        with connect() as db:
            db.execute("INSERT INTO local_accounts VALUES (?, ?, ?, ?, ?)",
                       (subject, username, key, salt, hashed))
            return _session(db, request, subject, username)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "Username is already in use") from exc


def login(request: Request, username: str, password: str) -> JSONResponse:
    require_origin(request)
    limit_auth_attempts(request)
    key = username_key(username)
    with connect() as db:
        row = db.execute(
            "SELECT subject, username, salt, password_hash FROM local_accounts WHERE username_key = ?",
            (key,),
        ).fetchone()
    salt = row[2] if row else bytes(16)
    expected = row[3] if row else bytes(32)
    if not hmac.compare_digest(password_hash(password, salt), expected) or row is None:
        raise HTTPException(401, "Invalid username or password")
    with connect() as db:
        return _session(db, request, row[0], row[1])


def current_user(request: Request) -> dict[str, str] | None:
    session = request.cookies.get(SESSION_COOKIE)
    if not session:
        return None
    with connect() as db:
        row = db.execute(
            "SELECT a.subject, a.username FROM local_sessions s JOIN local_accounts a ON a.subject = s.subject "
            "WHERE s.digest = ? AND s.expires > ?",
            (session_digest(session), int(time.time())),
        ).fetchone()
    return {"subject": row[0], "name": row[1]} if row else None


def authenticated(request: Request, *, mutation: bool = False) -> dict[str, str]:
    if mutation:
        require_origin(request)
    user = current_user(request)
    if user is None:
        raise HTTPException(401, "Sign in to use your champion pool")
    return user


def logout(request: Request) -> JSONResponse:
    authenticated(request, mutation=True)
    with connect() as db:
        db.execute("DELETE FROM local_sessions WHERE digest = ?",
                   (session_digest(request.cookies[SESSION_COOKIE]),))
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/", secure=request.url.scheme == "https",
                           httponly=True, samesite="lax")
    return response


def get_pool(subject: str, role: str) -> list[str]:
    with connect() as db:
        rows = db.execute("SELECT champion FROM champion_pools WHERE subject = ? AND role = ? ORDER BY champion",
                          (subject, role)).fetchall()
    return [row[0] for row in rows]


def put_pool(subject: str, role: str, champions: list[str]) -> list[str]:
    options = draft_suggestions.draft_options()["champions"]
    names = {name.casefold(): name for name in options}
    resolved = draft_suggestions._resolve_names(champions, names, "Pool")
    with connect() as db:
        db.execute("DELETE FROM champion_pools WHERE subject = ? AND role = ?", (subject, role))
        db.executemany("INSERT INTO champion_pools VALUES (?, ?, ?)",
                       [(subject, role, champion) for champion in resolved])
    return sorted(resolved, key=str.casefold)
