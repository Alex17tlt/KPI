"""Standalone buying-requests overview and fast HTML partial endpoint."""
import re

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User
from app.security import current_user
from app.services.slack_requests import build_requests_view
from app.web import render, templates

router = APIRouter()
_SAFE_BASE_RE = re.compile(r"^(?:/requests|/(?:d|w)/[a-z0-9-]+)$")
_SAFE_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


@router.get("/requests")
def requests_overview(
    request: Request,
    req_period: str = "month",
    req_date: str | None = None,
    req_from: str | None = None,
    req_to: str | None = None,
    req_channel: str = "",
    req_handler: str = "",
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    requests_view = build_requests_view(
        db,
        period=req_period,
        ref_date=req_date,
        date_from=req_from,
        date_to=req_to,
        channel_id=req_channel,
        handler_id=req_handler,
    )
    return render(request, "requests.html", requests_view=requests_view)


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
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    safe_base = req_base if _SAFE_BASE_RE.match(req_base or "") else "/requests"
    safe_month = req_month if _SAFE_MONTH_RE.match(req_month or "") else ""
    requests_view = build_requests_view(
        db,
        period=req_period,
        ref_date=req_date,
        date_from=req_from,
        date_to=req_to,
        channel_id=req_channel,
        handler_id=req_handler,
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
