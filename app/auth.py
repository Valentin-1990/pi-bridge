import hashlib
import hmac
import secrets
import time

from fastapi import HTTPException, Request

SESSION_TTL = 12 * 3600
_sessions: dict[str, float] = {}
COOKIE = "pibridge_session"
DEFAULT_PASSWORD = "admin"


def hash_password(pw: str) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000).hex()
    return f"pbkdf2_sha256$200000${salt}${h}"


def verify_password(pw: str, stored: str) -> bool:
    if not stored:  # пароль ще не задано: тимчасово діє пароль за замовчуванням
        return hmac.compare_digest(pw, DEFAULT_PASSWORD)
    try:
        _, it, salt, h = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it)).hex()
        return hmac.compare_digest(calc, h)
    except ValueError:
        return False


def new_session() -> str:
    tok = secrets.token_urlsafe(32)
    _sessions[tok] = time.time() + SESSION_TTL
    return tok


def drop_session(tok: str | None) -> None:
    _sessions.pop(tok or "", None)


def drop_all() -> None:
    _sessions.clear()


def require_auth(request: Request) -> None:
    tok = request.cookies.get(COOKIE)
    exp = _sessions.get(tok or "")
    if not exp or exp < time.time():
        raise HTTPException(401, "Потрібен вхід")
    # захист від CSRF: зміни лише з нашої сторінки (заголовок ставить app.js)
    if request.method not in ("GET", "HEAD") and request.headers.get("x-requested-with") != "pibridge":
        raise HTTPException(403, "CSRF")
