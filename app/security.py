import hashlib
import hmac
import secrets
import time
from collections import defaultdict
from urllib.parse import urlencode

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models import User

REQUESTS_GUEST_COOKIE = "kpi_requests_guest"
REQUESTS_INVITE_PARAM = "invite"

_ph = PasswordHasher()
_DUMMY_HASH = _ph.hash("dummy-password-for-timing")


def hash_password(password: str) -> str:
    return _ph.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    try:
        return _ph.verify(password_hash or _DUMMY_HASH, password) and password_hash is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    try:
        return _ph.check_needs_rehash(password_hash)
    except InvalidHashError:
        return False


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def new_token() -> tuple[str, str]:
    raw = secrets.token_urlsafe(32)
    return raw, hash_token(raw)


def temp_password(length: int = 12) -> str:
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))


class LoginRequired(Exception):
    pass


class PasswordChangeRequired(Exception):
    pass


class Forbidden(Exception):
    pass


ALLOWED_WHILE_FORCED = {"/account/password", "/logout", "/admin/stop-impersonation"}


def load_session_user(request: Request, db: Session) -> User | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    user = db.get(User, uid)
    if user is None or user.status != "active" or user.session_version != request.session.get("sv"):
        request.session.clear()
        return None
    return user


def login_session(request: Request, user: User) -> None:
    request.session.clear()
    request.session.update({"uid": user.id, "sv": user.session_version})


def _bind_session_user(request: Request, db: Session, user: User) -> User:
    request.state.user = user
    from app.services.notifications import unread_count
    request.state.unread = unread_count(db, user)
    if user.must_change_password and request.url.path not in ALLOWED_WHILE_FORCED:
        raise PasswordChangeRequired()
    return user


def optional_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    user = load_session_user(request, db)
    if user is None:
        return None
    return _bind_session_user(request, db, user)


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = optional_user(request, db)
    if user is None:
        raise LoginRequired()
    return user


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def secrets_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(_digest(left), _digest(right))


def requests_invite_enabled() -> bool:
    return bool(settings.REQUESTS_INVITE_SECRET)


def requests_invite_matches(value: str | None) -> bool:
    secret = settings.REQUESTS_INVITE_SECRET
    return bool(secret and value and secrets_equal(value, secret))


def requests_guest_cookie_value() -> str:
    payload = f"requests-guest:v1:{settings.REQUESTS_INVITE_SECRET}"
    return hmac.new(settings.SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()


def has_requests_guest_access(request: Request) -> bool:
    if not requests_invite_enabled():
        return False
    raw = request.cookies.get(REQUESTS_GUEST_COOKIE, "")
    expected = requests_guest_cookie_value()
    return bool(raw) and secrets_equal(raw, expected)


def requests_invite_url() -> str:
    secret = settings.REQUESTS_INVITE_SECRET
    if not secret:
        return ""
    return f"{settings.BASE_URL}/requests?{urlencode({REQUESTS_INVITE_PARAM: secret})}"


def requests_url_without_invite(request: Request) -> str:
    params = [(k, v) for k, v in request.query_params.multi_items() if k != REQUESTS_INVITE_PARAM]
    if not params:
        return "/requests"
    return "/requests?" + urlencode(params)


def set_requests_guest_cookie(response) -> None:
    response.set_cookie(
        REQUESTS_GUEST_COOKIE,
        requests_guest_cookie_value(),
        max_age=settings.SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=settings.COOKIE_SECURE,
        path="/requests",
    )


def require_founder(user: User = Depends(current_user)) -> User:
    if not user.is_founder:
        raise Forbidden()
    return user


def require_admin(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise Forbidden()
    return user


class RateLimiter:
    """Tiny in-memory limiter (single process is fine for the MVP)."""

    def __init__(self):
        self._hits: dict[str, list[float]] = defaultdict(list)

    def blocked(self, key: str, limit: int = 10, window: int = 900) -> bool:
        now = time.time()
        self._hits[key] = [t for t in self._hits[key] if now - t < window]
        return len(self._hits[key]) >= limit

    def hit(self, key: str) -> None:
        self._hits[key].append(time.time())

    def reset(self, key: str) -> None:
        self._hits.pop(key, None)


limiter = RateLimiter()
