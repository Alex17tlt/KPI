"""Unified requests overview with tabs (buying, dept, finance) and fast HTML partial endpoint."""
import re

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models import Department, User
from app.routers.requests_share import list_active_share_links
from app.security import current_user
from app.services.dept_requests_stats import build_dept_requests_view
from app.services.slack_requests import build_requests_view
from app.web import render, templates

router = APIRouter()
_SAFE_BASE_RE = re.compile(r"^(?:/requests|/(?:d|w)/[a-z0-9-]+)$")
_SAFE_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_VALID_TABS = ("buying", "dept", "finance")


def _dept_tab_label(db: Session) -> str:
    dept = db.scalar(
        select(Department).where(Department.request_queue_key == settings.DEPT_REQ_QUEUE_KEY).limit(1)
    )
    return dept.name if dept is not None else settings.DEPT_REQ_DEPARTMENT_NAME


def _source_tabs(db: Session) -> list[dict[str, str]]:
    return [
        {"key": "buying", "label": "Заявки баинга"},
        {"key": "dept", "label": _dept_tab_label(db)},
        {"key": "finance", "label": "Финансовые заявки"},
    ]


@router.get("/requests")
def requests_overview(
    request: Request,
    tab: str = "buying",
    req_period: str = "month",
    req_date: str | None = None,
    req_from: str | None = None,
    req_to: str | None = None,
    req_channel: str = "",
    req_handler: str = "",
    dr_status: str = "",
    dr_cons: str = "",
    dr_prio: str = "",
    dr_tag: str = "",
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    active_tab = tab if tab in _VALID_TABS else "buying"
    ctx: dict = {
        "active_tab": active_tab,
        "source_tabs": _source_tabs(db),
        "requests_view": None,
        "dept_requests_view": None,
        "dept_requests_title": _dept_tab_label(db),
        "share_links": [],
        "created_share_url": request.session.pop("created_share_url", None),
    }
    if active_tab == "buying":
        ctx["requests_view"] = build_requests_view(
            db,
            period=req_period,
            ref_date=req_date,
            date_from=req_from,
            date_to=req_to,
            channel_id=req_channel,
            handler_id=req_handler,
        )
    elif active_tab == "dept":
        qk = settings.DEPT_REQ_QUEUE_KEY
        ctx["dept_requests_view"] = build_dept_requests_view(
            db,
            queue_key=qk,
            period=req_period,
            ref_date=req_date,
            date_from=req_from,
            date_to=req_to,
            status=dr_status,
            consumable_type=dr_cons,
            priority=dr_prio,
            tag=dr_tag,
        )
        if user.is_founder:
            ctx["share_links"] = list_active_share_links(db, qk)
    return render(request, "requests.html", **ctx)


@router.get("/requests/panel")
def requests_panel(
    request: Request,
    req_tab: str = "buying",
    req_period: str = "month",
    req_date: str | None = None,
    req_from: str | None = None,
    req_to: str | None = None,
    req_channel: str = "",
    req_handler: str = "",
    dr_status: str = "",
    dr_cons: str = "",
    dr_prio: str = "",
    dr_tag: str = "",
    req_base: str = "/requests",
    req_month: str = "",
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    safe_base = req_base if _SAFE_BASE_RE.match(req_base or "") else "/requests"
    safe_month = req_month if _SAFE_MONTH_RE.match(req_month or "") else ""
    if req_tab == "dept":
        qk = settings.DEPT_REQ_QUEUE_KEY
        view = build_dept_requests_view(
            db,
            queue_key=qk,
            period=req_period,
            ref_date=req_date,
            date_from=req_from,
            date_to=req_to,
            status=dr_status,
            consumable_type=dr_cons,
            priority=dr_prio,
            tag=dr_tag,
            month_hint=safe_month or None,
        )
        return templates.TemplateResponse(
            request,
            "_sec_dept_requests.html",
            {
                "dept_requests_view": view,
                "dept_requests_title": _dept_tab_label(db),
                "req_base": safe_base,
                "req_month": safe_month,
                "req_tab": "dept" if safe_base == "/requests" else "",
                "req_panel_url": "/requests/panel",
                "user": user,
                "share_links": list_active_share_links(db, qk) if user.is_founder else [],
                "is_shared": False,
            },
            headers={"Cache-Control": "no-store"},
        )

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
