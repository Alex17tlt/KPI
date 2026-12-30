"""Read-only stakeholder magic links for all request tabs (buying, farm_requests, finance)."""
from __future__ import annotations

import re
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.engine.calendar import iso, parse_ts, utcnow
from app.models import Department, RequestShareLink, User
from app.security import hash_token, limiter, new_token, require_founder
from app.services.farm_requests_stats import build_farm_requests_view
from app.services.slack_requests import build_requests_view
from app.web import flash, templates

router = APIRouter()

_SAFE_NEXT_RE = re.compile(r"^/(?:requests(?:\?tab=[a-z0-9_-]+)?|d/[a-z0-9-]+)$")
_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow",
    "Referrer-Policy": "no-referrer",
}


def list_active_share_links(db: Session, queue_key: str) -> list[RequestShareLink]:
    now = utcnow()
    rows = list(
        db.scalars(
            select(RequestShareLink)
            .where(
                RequestShareLink.queue_key == queue_key,
                RequestShareLink.requester_tg_id.is_(None),
                RequestShareLink.revoked_at.is_(None),
            )
            .order_by(RequestShareLink.id.desc())
        )
    )
    return [r for r in rows if not r.expires_at or parse_ts(r.expires_at) > now]


def _queue_title(db: Session, queue_key: str) -> str:
    if queue_key == "buying":
        return "Заявки баинга"
    if queue_key == "finance":
        return "Финансовые заявки"
    dept = db.scalar(select(Department).where(Department.request_queue_key == queue_key).limit(1))
    if dept is not None:
        return dept.name
    return settings.FARM_REQUESTS_DEPARTMENT_NAME


def _valid_share_link(request: Request, db: Session, token: str) -> RequestShareLink:
    client_ip = request.client.host if request.client else "unknown"
    rate_key = f"share:{client_ip}"
    if limiter.blocked(rate_key, limit=120, window=60):
        raise HTTPException(429, "Слишком много запросов. Попробуйте позже.")
    raw = (token or "").strip()
    if len(raw) < 20 or len(raw) > 200:
        limiter.hit(rate_key)
        raise HTTPException(404, "Ссылка недействительна или отозвана.")
    digest = hash_token(raw)
    link = db.scalar(select(RequestShareLink).where(RequestShareLink.token_hash == digest))
    if link is None or link.revoked_at is not None:
        limiter.hit(rate_key)
        raise HTTPException(404, "Ссылка недействительна или отозвана.")
    now = utcnow()
    if link.expires_at:
        try:
            if parse_ts(link.expires_at) <= now:
                raise HTTPException(404, "Срок действия ссылки истёк.")
        except (TypeError, ValueError):
            raise HTTPException(404, "Ссылка недействительна или отозвана.") from None
    link.last_used_at = iso(now)
    db.commit()
    return link


@router.post("/requests/share")
def create_share_link(
    request: Request,
    queue_key: str = Form(""),
    label: str = Form(""),
    expires_days: str = Form("30"),
    next_url: str = Form("/requests?tab=farm"),
    user: User = Depends(require_founder),
    db: Session = Depends(get_db),
):
    safe_next = next_url if _SAFE_NEXT_RE.match(next_url or "") else "/requests?tab=farm"
    qk = (queue_key or settings.FARM_REQUESTS_QUEUE_KEY).strip()[:40]
    clean_label = (label or "").strip()[:200] or "Ссылка для стейкхолдеров"
    expires_at: str | None = None
    raw_days = (expires_days or "").strip()
    if raw_days and raw_days != "never":
        try:
            days = int(raw_days)
        except ValueError:
            flash(request, "Некорректный срок действия ссылки.", "error")
            return RedirectResponse(safe_next, status_code=303)
        if not 1 <= days <= 365:
            flash(request, "Срок действия: от 1 до 365 дней.", "error")
            return RedirectResponse(safe_next, status_code=303)
        expires_at = iso(utcnow() + timedelta(days=days))

    raw_token, token_hash = new_token()
    db.add(RequestShareLink(
        queue_key=qk,
        label=clean_label,
        token_hash=token_hash,
        token_raw=raw_token,
        created_by_id=user.id,
        expires_at=expires_at,
    ))
    db.commit()
    full_url = f"{settings.BASE_URL}/s/requests/{raw_token}"
    request.session["created_share_url"] = full_url
    flash(request, "Ссылка создана.")
    return RedirectResponse(safe_next, status_code=303)


@router.post("/requests/share/{link_id}/revoke")
def revoke_share_link(
    request: Request,
    link_id: int,
    next_url: str = Form("/requests?tab=farm"),
    user: User = Depends(require_founder),
    db: Session = Depends(get_db),
):
    safe_next = next_url if _SAFE_NEXT_RE.match(next_url or "") else "/requests?tab=farm"
    link = db.get(RequestShareLink, link_id)
    if link is None:
        flash(request, "Ссылка не найдена.", "error")
        return RedirectResponse(safe_next, status_code=303)
    if link.revoked_at is None:
        link.revoked_at = iso(utcnow())
        db.commit()
        flash(request, f"Ссылка «{link.label}» отозвана.")
    return RedirectResponse(safe_next, status_code=303)


@router.get("/s/requests/{token}")
def shared_requests_page(
    request: Request,
    token: str,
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
    dr_op: str = "",
    dr_kind: str = "",
    dr_acct_q: str = "",
    db: Session = Depends(get_db),
):
    link = _valid_share_link(request, db, token)
    is_personal = bool(link.requester_tg_id)
    ctx: dict = {
        "queue_title": "Мои фарм-заявки" if is_personal else _queue_title(db, link.queue_key),
        "share_label": link.label,
        "share_token": token,
        "req_base": f"/s/requests/{token}",
        "req_panel_url": f"/s/requests/{token}/panel",
        "is_shared": True,
        "personal_view": is_personal,
        "share_kind": "farm",
        "requests_view": None,
        "farm_requests_view": None,
    }
    if link.queue_key == "buying":
        ctx["share_kind"] = "buying"
        ctx["requests_view"] = build_requests_view(
            db,
            period=req_period,
            ref_date=req_date,
            date_from=req_from,
            date_to=req_to,
            channel_id=req_channel,
            handler_id=req_handler,
        )
    elif link.queue_key == "finance":
        ctx["share_kind"] = "finance"
    else:
        ctx["farm_requests_view"] = build_farm_requests_view(
            db,
            queue_key=link.queue_key,
            period=req_period,
            ref_date=req_date,
            date_from=req_from,
            date_to=req_to,
            status=dr_status,
            consumable_type=dr_cons,
            priority=dr_prio,
            tag="" if is_personal else dr_tag,
            operator="" if is_personal else dr_op,
            request_kind=dr_kind,
            acct_q=dr_acct_q,
            requester_tg_id=link.requester_tg_id,
            personal_view=is_personal,
        )
    return templates.TemplateResponse(
        request,
        "requests_shared.html",
        ctx,
        headers=_SECURITY_HEADERS,
    )


@router.get("/s/requests/{token}/panel")
def shared_requests_panel(
    request: Request,
    token: str,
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
    dr_op: str = "",
    dr_kind: str = "",
    dr_acct_q: str = "",
    db: Session = Depends(get_db),
):
    link = _valid_share_link(request, db, token)
    if link.queue_key == "buying":
        view = build_requests_view(
            db,
            period=req_period,
            ref_date=req_date,
            date_from=req_from,
            date_to=req_to,
            channel_id=req_channel,
            handler_id=req_handler,
        )
        return templates.TemplateResponse(
            request,
            "_sec_requests.html",
            {
                "requests_view": view,
                "req_base": f"/s/requests/{token}",
                "req_panel_url": f"/s/requests/{token}/panel",
                "req_month": "",
            },
            headers=_SECURITY_HEADERS,
        )
    if link.queue_key == "finance":
        raise HTTPException(404, "Фильтры для этого раздела пока недоступны.")
    is_personal = bool(link.requester_tg_id)
    view = build_farm_requests_view(
        db,
        queue_key=link.queue_key,
        period=req_period,
        ref_date=req_date,
        date_from=req_from,
        date_to=req_to,
        status=dr_status,
        consumable_type=dr_cons,
        priority=dr_prio,
        tag="" if is_personal else dr_tag,
        operator="" if is_personal else dr_op,
        request_kind=dr_kind,
        acct_q=dr_acct_q,
        requester_tg_id=link.requester_tg_id,
        personal_view=is_personal,
    )
    return templates.TemplateResponse(
        request,
        "_sec_farm_requests.html",
        {
            "farm_requests_view": view,
            "req_base": f"/s/requests/{token}",
            "req_panel_url": f"/s/requests/{token}/panel",
            "req_month": "",
            "is_shared": True,
            "personal_view": is_personal,
        },
        headers=_SECURITY_HEADERS,
    )
