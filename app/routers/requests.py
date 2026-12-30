"""Unified requests overview with tabs (buying, dept, finance), guest invite, AI analysis, and partial endpoint."""
import re
import time
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models import Department, FarmAdAccount, FarmRequest, User
from app.routers.requests_share import list_active_share_links
from app.security import (
    REQUESTS_INVITE_PARAM,
    Forbidden,
    LoginRequired,
    has_requests_guest_access,
    limiter,
    optional_user,
    requests_invite_enabled,
    requests_invite_matches,
    requests_url_without_invite,
    set_requests_guest_cookie,
)
from app.services import ecards_sync
from app.services.farm_requests_fields import (
    format_cost,
    format_cost_input,
    normalize_account_id,
    parse_ad_account_cards,
    validate_card_number,
    validate_cost,
)
from app.services.farm_requests_stats import build_farm_requests_view
from app.services.requests_analysis import AnalysisError, find_analysis, run_analysis
from app.services.slack_requests import build_requests_view
from app.web import render, templates

router = APIRouter()
_SAFE_BASE_RE = re.compile(r"^(?:/requests|/(?:d|w)/[a-z0-9-]+)$")
_SAFE_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_VALID_TABS = ("buying", "farm", "finance")


def _dept_tab_label(db: Session) -> str:
    dept = db.scalar(
        select(Department).where(Department.request_queue_key == settings.FARM_REQUESTS_QUEUE_KEY).limit(1)
    )
    return dept.name if dept is not None else settings.FARM_REQUESTS_DEPARTMENT_NAME


def _source_tabs(db: Session) -> list[dict[str, str]]:
    return [
        {"key": "buying", "label": "Заявки по аккаунтам (Олеся)"},
        {"key": "farm", "label": _dept_tab_label(db)},
        {"key": "finance", "label": "Финансовые заявки"},
    ]


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _invite_limited(request: Request) -> bool:
    return limiter.blocked(f"requests-invite:{_client_ip(request)}", limit=20, window=900)


def _has_full_requests_access(user: User | None) -> bool:
    return user is not None and (user.is_founder or user.role == "viewer")


def _deny_guest(request: Request, user: User | None, *, as_page: bool):
    if as_page and requests_invite_enabled():
        return render(request, "requests_invite.html", status_code=403)
    if user is None and not requests_invite_enabled():
        raise LoginRequired()
    raise Forbidden()


def _ensure_requests_access(request: Request, user: User | None, *, as_page: bool):
    """Allow founders/viewers directly; employees and guests need the magic link."""
    if _has_full_requests_access(user):
        return None
    invite = request.query_params.get(REQUESTS_INVITE_PARAM)
    if invite:
        if _invite_limited(request):
            return _deny_guest(request, user, as_page=as_page)
        if requests_invite_matches(invite):
            limiter.reset(f"requests-invite:{_client_ip(request)}")
            if as_page:
                redirect = RedirectResponse(requests_url_without_invite(request), status_code=303)
                set_requests_guest_cookie(redirect)
                return redirect
            return None
        limiter.hit(f"requests-invite:{_client_ip(request)}")
        return _deny_guest(request, user, as_page=as_page)
    if has_requests_guest_access(request):
        return None
    return _deny_guest(request, user, as_page=as_page)


def can_analyze_requests(request: Request, user: User | None) -> bool:
    if _has_full_requests_access(user):
        return user.is_founder
    return has_requests_guest_access(request)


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


def _analysis_fragment(request: Request, requests_view: dict, analysis, error: str | None = None,
                       status_code: int = 200):
    return templates.TemplateResponse(
        request,
        "_sec_requests_analysis.html",
        {
            "requests_view": requests_view,
            "requests_analysis": analysis,
            "analysis_error": error,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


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
    dr_op: str = "",
    dr_kind: str = "",
    dr_acct_q: str = "",
    user: User | None = Depends(optional_user),
    db: Session = Depends(get_db),
):
    denied = _ensure_requests_access(request, user, as_page=True)
    if denied is not None:
        return denied

    full_access = _has_full_requests_access(user)
    if tab == "dept":
        if not full_access:
            raise Forbidden() if user is not None else LoginRequired()
        params = [(k, "farm" if k == "tab" else v) for k, v in request.query_params.multi_items()]
        return RedirectResponse(f"/requests?{urlencode(params)}", status_code=303)

    active_tab = tab if tab in _VALID_TABS else "buying"
    # Buying-requests invite guests (including employees using the magic link) only have access to the buying tab.
    if not full_access and active_tab != "buying":
        raise Forbidden() if user is not None else LoginRequired()

    ctx: dict = {
        "active_tab": active_tab,
        "source_tabs": _source_tabs(db) if full_access else [{"key": "buying", "label": "Заявки баинга"}],
        "requests_view": None,
        "farm_requests_view": None,
        "farm_requests_title": _dept_tab_label(db),
        "share_links": [],
        "share_base_url": settings.BASE_URL,
        "created_share_url": request.session.pop("created_share_url", None) if full_access else None,
        "ecards_sync_msg": request.session.pop("ecards_sync_msg", None) if full_access else None,
    }
    if active_tab == "buying":
        requests_view = _requests_view(
            db, req_period, req_date, req_from, req_to, req_channel, req_handler,
        )
        ctx["requests_view"] = requests_view
        if can_analyze_requests(request, user):
            ctx["can_analyze_requests"] = True
            ctx["requests_analysis"] = find_analysis(
                db, requests_view["date_from"], requests_view["date_to"]
            )
        if user is not None and user.is_founder:
            ctx["share_links"] = list_active_share_links(db, "buying")
    elif active_tab == "farm":
        qk = settings.FARM_REQUESTS_QUEUE_KEY
        ctx["farm_requests_view"] = build_farm_requests_view(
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
            operator=dr_op,
            request_kind=dr_kind,
            acct_q=dr_acct_q,
        )
        if user is not None and user.is_founder:
            ctx["share_links"] = list_active_share_links(db, qk)
    elif active_tab == "finance":
        if user is not None and user.is_founder:
            ctx["share_links"] = list_active_share_links(db, "finance")
    return render(request, "requests.html", **ctx)


def _analysis_view(db: Session, req_period: str, req_date: str | None, req_from: str | None,
                   req_to: str | None, req_channel: str, req_handler: str):
    requests_view = _requests_view(
        db, req_period, req_date, req_from, req_to, req_channel, req_handler,
    )
    analysis = find_analysis(db, requests_view["date_from"], requests_view["date_to"])
    return requests_view, analysis


@router.get("/requests/analysis")
def requests_analysis_fragment(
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
    denied = _ensure_requests_access(request, user, as_page=False)
    if denied is not None:
        return denied
    if not can_analyze_requests(request, user):
        raise Forbidden()
    requests_view, analysis = _analysis_view(
        db, req_period, req_date, req_from, req_to, req_channel, req_handler,
    )
    return _analysis_fragment(request, requests_view, analysis)


@router.post("/requests/analyze")
def requests_analyze(
    request: Request,
    req_period: str = Form("month"),
    req_date: str = Form(""),
    req_from: str = Form(""),
    req_to: str = Form(""),
    req_channel: str = Form(""),
    req_handler: str = Form(""),
    force: str = Form(""),
    user: User | None = Depends(optional_user),
    db: Session = Depends(get_db),
):
    denied = _ensure_requests_access(request, user, as_page=False)
    if denied is not None:
        return denied
    if not can_analyze_requests(request, user):
        raise Forbidden()
    requests_view, analysis = _analysis_view(
        db, req_period, req_date or None, req_from or None, req_to or None, req_channel, req_handler,
    )
    try:
        analysis = run_analysis(
            db,
            date_from=requests_view["date_from"],
            date_to=requests_view["date_to"],
            range_label=requests_view["range_label"],
            user_id=user.id if user is not None else None,
            force=force == "1",
        )
        return _analysis_fragment(request, requests_view, analysis)
    except AnalysisError as e:
        return _analysis_fragment(request, requests_view, analysis, error=str(e), status_code=502)


@router.post("/requests/ecards/sync")
def requests_ecards_sync(
    request: Request,
    next_url: str = Form("/requests?tab=farm"),
    user: User | None = Depends(optional_user),
    db: Session = Depends(get_db),
):
    denied = _ensure_requests_access(request, user, as_page=False)
    if denied is not None:
        return denied
    if not _has_full_requests_access(user):
        raise Forbidden()
    safe_next = next_url if (next_url or "").startswith("/requests") else "/requests?tab=farm"
    if not ecards_sync.enabled():
        request.session["ecards_sync_msg"] = "eCards API не настроен (укажите ECARDS_API_KEY в .env)."
        return RedirectResponse(safe_next, status_code=303)
    res = ecards_sync.pull_card_spend(db)
    parts = [f"проверено карт: {res['cards_checked']}", f"обновлено: {res['cards_updated']}"]
    if res["cards_missing"]:
        parts.append(f"не найдено: {res['cards_missing']}")
    if res["cards_failed"]:
        parts.append(f"ошибок: {res['cards_failed']}")
    if res.get("excluded_ops"):
        parts.append(f"исключено не-рекламных операций: {res['excluded_ops']} (${res['excluded_spend']:g})")
    request.session["ecards_sync_msg"] = "eCards: " + ", ".join(parts) + "."
    return RedirectResponse(safe_next, status_code=303)


@router.post("/requests/ad-accounts/{acct_id}/card")
def requests_update_ad_account_card(
    acct_id: int,
    request: Request,
    card_number: str = Form(""),
    next_url: str = Form("/requests?tab=farm"),
    user: User | None = Depends(optional_user),
    db: Session = Depends(get_db),
):
    denied = _ensure_requests_access(request, user, as_page=False)
    if denied is not None:
        return denied
    if not _has_full_requests_access(user):
        raise Forbidden()
    safe_next = next_url if (next_url or "").startswith("/requests") else "/requests?tab=farm"
    acct = db.get(FarmAdAccount, acct_id)
    if acct is None:
        request.session["ecards_sync_msg"] = "Рекламный кабинет не найден."
        return RedirectResponse(safe_next, status_code=303)

    raw = (card_number or "").strip()
    if raw:
        try:
            new_card = validate_card_number(raw)
        except ValueError as exc:
            request.session["ecards_sync_msg"] = f"{acct.account_id}: {exc}"
            return RedirectResponse(safe_next, status_code=303)
    else:
        new_card = ""

    old_card = (acct.card_number or "").strip()
    acct.card_number = new_card
    acct.updated_at = time.time()
    if new_card != old_card:
        acct.ecards_card_id = None
        acct.card_spend = None
        acct.card_spend_synced_at = None

    if acct.request_id is not None:
        req = db.get(FarmRequest, acct.request_id)
        if req is not None:
            comp = dict(req.completion_data_json or {})
            pairs = parse_ad_account_cards(comp.get("ad_account_cards"))
            target_key = normalize_account_id(acct.account_id).lower()
            updated_pair = False
            for pair in pairs:
                if pair["account_id"].lower() == target_key:
                    pair["card_number"] = new_card
                    updated_pair = True
                    break
            if not updated_pair and new_card:
                pairs.append({"account_id": acct.account_id, "card_number": new_card})
            if pairs:
                comp["ad_account_cards"] = pairs
                req.completion_data_json = comp
                req.updated_at = time.time()
    db.commit()

    if new_card and new_card != old_card and ecards_sync.enabled():
        sync_res = ecards_sync.pull_card_spend(db, card_numbers={new_card})
        if sync_res["cards_updated"]:
            db.refresh(acct)
            spend_note = f"${acct.card_spend:g}" if acct.card_spend is not None else "—"
            request.session["ecards_sync_msg"] = (
                f"Карта для {acct.account_id} сохранена: {new_card} (спенд eCards: {spend_note})."
            )
        elif sync_res["cards_missing"]:
            request.session["ecards_sync_msg"] = (
                f"Карта для {acct.account_id} сохранена: {new_card} (в eCards пока не найдена)."
            )
        else:
            request.session["ecards_sync_msg"] = (
                f"Карта для {acct.account_id} сохранена: {new_card} (ошибка синхронизации eCards)."
            )
    elif new_card:
        request.session["ecards_sync_msg"] = f"Карта для {acct.account_id} сохранена: {new_card}."
    else:
        request.session["ecards_sync_msg"] = f"Карта для {acct.account_id} очищена."
    return RedirectResponse(safe_next, status_code=303)


def _wants_json(request: Request) -> bool:
    return (
        request.headers.get("x-requested-with") == "fetch"
        or "application/json" in (request.headers.get("accept") or "").lower()
    )


@router.post("/requests/farm/{req_id}/cost")
def requests_update_farm_cost(
    req_id: int,
    request: Request,
    cost: str = Form(""),
    next_url: str = Form("/requests?tab=farm"),
    user: User | None = Depends(optional_user),
    db: Session = Depends(get_db),
):
    wants_json = _wants_json(request)
    if not _has_full_requests_access(user):
        if wants_json:
            if user is None and not has_requests_guest_access(request):
                return JSONResponse({"ok": False, "error": "Сессия истекла. Войдите снова."}, status_code=401)
            return JSONResponse({"ok": False, "error": "Недостаточно прав."}, status_code=403)
        denied = _ensure_requests_access(request, user, as_page=False)
        if denied is not None:
            return denied
        raise Forbidden()
    safe_next = next_url if (next_url or "").startswith("/requests") else "/requests?tab=farm"

    def _err(msg: str, status_code: int):
        if wants_json:
            return JSONResponse({"ok": False, "error": msg}, status_code=status_code)
        request.session["ecards_sync_msg"] = msg
        return RedirectResponse(safe_next, status_code=303)

    req = db.get(FarmRequest, req_id)
    if req is None:
        return _err("Заявка не найдена.", 404)
    if req.status != "done":
        return _err("Редактировать Cost можно только для завершённых заявок.", 400)

    try:
        new_cost = validate_cost(cost)
    except ValueError as exc:
        return _err(str(exc), 400)

    req.cost = new_cost
    comp = dict(req.completion_data_json or {})
    comp["cost"] = new_cost
    req.completion_data_json = comp
    req.updated_at = time.time()
    db.commit()

    currency = settings.FARM_REQUESTS_COST_CURRENCY
    cost_label = format_cost(new_cost, currency)
    cost_input = format_cost_input(new_cost)
    if wants_json:
        return JSONResponse({
            "ok": True,
            "id": req.id,
            "cost": new_cost,
            "cost_label": cost_label,
            "cost_input": cost_input,
        })
    request.session["ecards_sync_msg"] = f"Cost для заявки #{req.id} сохранён: {cost_label}."
    return RedirectResponse(safe_next, status_code=303)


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
    dr_op: str = "",
    dr_kind: str = "",
    dr_acct_q: str = "",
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
    if req_tab in ("farm", "dept"):
        if not _has_full_requests_access(user):
            raise Forbidden()
        qk = settings.FARM_REQUESTS_QUEUE_KEY
        view = build_farm_requests_view(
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
            operator=dr_op,
            request_kind=dr_kind,
            acct_q=dr_acct_q,
            month_hint=safe_month or None,
        )
        return templates.TemplateResponse(
            request,
            "_sec_farm_requests.html",
            {
                "farm_requests_view": view,
                "farm_requests_title": _dept_tab_label(db),
                "req_base": safe_base,
                "req_month": safe_month,
                "req_tab": "farm" if safe_base == "/requests" else "",
                "req_panel_url": "/requests/panel",
                "user": user,
                "share_links": list_active_share_links(db, qk) if user.is_founder else [],
                "share_base_url": settings.BASE_URL,
                "is_shared": False,
            },
            headers={"Cache-Control": "no-store"},
        )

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
