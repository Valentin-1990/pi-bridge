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


def ws_allowed(ws) -> bool:
    """WebSocket: та сама сесія, що й у сторінки, і запит саме з нашої сторінки (Origin = Host)."""
    tok = ws.cookies.get(COOKIE)
    exp = _sessions.get(tok or "")
    if not exp or exp < time.time():
        return False
    origin = ws.headers.get("origin", "")
    origin_host = origin.split("://", 1)[-1]
    # tailscale serve (HTTPS) може передати справжнє ім'я в X-Forwarded-Host; браузер не дає сторонній сторінці його підмінити
    hosts = {ws.headers.get("host", ""), ws.headers.get("x-forwarded-host", "")} - {""}
    return bool(origin_host) and origin_host in hosts


def require_auth_or_key(request: Request) -> None:
    """Сесія веб-інтерфейсу або ключ керування (Authorization: Bearer ...) — для QGroundControl."""
    from . import config
    h = request.headers.get("authorization", "")
    if h.lower().startswith("bearer "):
        key = config.load().control_key
        if key and hmac.compare_digest(h[7:].strip().encode(), key.encode()):
            return
        raise HTTPException(401, "Невірний ключ керування")
    require_auth(request)
