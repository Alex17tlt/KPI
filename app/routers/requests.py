"""Standalone buying-requests overview and fast HTML partial endpoint."""
import re

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User
from app.security import (
    REQUESTS_INVITE_PARAM,
    Forbidden,
    LoginRequired,
    has_requests_guest_access,
    limiter,
    optional_user,
    requests_invite_enabled,
    requests_invite_matches,
    requests_invite_url,
    requests_url_without_invite,
    set_requests_guest_cookie,
)
from app.services.slack_requests import build_requests_view
from app.web import render, templates

router = APIRouter()
_SAFE_BASE_RE = re.compile(r"^(?:/requests|/(?:d|w)/[a-z0-9-]+)$")
_SAFE_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _invite_limited(request: Request) -> bool:
    return limiter.blocked(f"requests-invite:{_client_ip(request)}", limit=20, window=900)


def _deny_guest(request: Request, *, as_page: bool):
    if as_page and requests_invite_enabled():
        return render(request, "requests_invite.html", status_code=403)
    if not requests_invite_enabled():
        raise LoginRequired()
    raise Forbidden()


def _ensure_requests_access(request: Request, user: User | None, *, as_page: bool):
    """Allow logged-in users, or guests who arrived via the invite link."""
    if user is not None:
        return None
    invite = request.query_params.get(REQUESTS_INVITE_PARAM)
    if invite:
        if _invite_limited(request):
            return _deny_guest(request, as_page=as_page)
        if requests_invite_matches(invite):
            limiter.reset(f"requests-invite:{_client_ip(request)}")
            if as_page:
                redirect = RedirectResponse(requests_url_without_invite(request), status_code=303)
                set_requests_guest_cookie(redirect)
                return redirect
            return None
        limiter.hit(f"requests-invite:{_client_ip(request)}")
        return _deny_guest(request, as_page=as_page)
    if has_requests_guest_access(request):
        return None
    return _deny_guest(request, as_page=as_page)


def _requests_view(db: Session, req_period: str, req_date: str | None, req_from: str | None,
                   req_to: str | None, req_channel: str, req_handler: str, month_hint: str | None = None):
    return build_requests_view(
        db,
        period=req_period,
        ref_date=req_date,
        date_from=req_from,
        date_to=req_to,
        channel_id=req_channel,
        handler_id=req_handler,
        month_hint=month_hint,
    )


@router.get("/requests")
def requests_overview(
    request: Request,
    req_period: str = "month",
    req_date: str | None = None,
    req_from: str | None = None,
    req_to: str | None = None,
    req_channel: str = "",
    req_handler: str = "",
    user: User | None = Depends(optional_user),
    db: Session = Depends(get_db),
):
    denied = _ensure_requests_access(request, user, as_page=True)
    if denied is not None:
        return denied
    ctx = {"requests_view": _requests_view(
        db, req_period, req_date, req_from, req_to, req_channel, req_handler,
    )}
    if user is not None and user.is_admin:
        ctx["requests_invite_url"] = requests_invite_url()
    return render(request, "requests.html", **ctx)


@router.get("/requests/panel")
def requests_panel(
    request: Request,
    req_period: str = "month",
    req_date: str | None = None,
    req_from: str | None = None,
    req_to: str | None = None,
    req_channel: str = "",
    req_handler: str = "",
    req_base: str = "/requests",
    req_month: str = "",
    user: User | None = Depends(optional_user),
    db: Session = Depends(get_db),
):
    denied = _ensure_requests_access(request, user, as_page=False)
    if denied is not None:
        return denied
    safe_base = req_base if _SAFE_BASE_RE.match(req_base or "") else "/requests"
    safe_month = req_month if _SAFE_MONTH_RE.match(req_month or "") else ""
    requests_view = _requests_view(
        db, req_period, req_date, req_from, req_to, req_channel, req_handler,
        month_hint=safe_month or None,
    )
    return templates.TemplateResponse(
        request,
        "_sec_requests.html",
        {
            "requests_view": requests_view,
            "req_base": safe_base,
            "req_month": safe_month,
        },
        headers={"Cache-Control": "no-store"},
    )
