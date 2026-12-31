"""Unified requests overview with tabs (buying, dept, finance), guest invite, AI analysis, and partial endpoint."""
import hashlib
import json
import math
import re
import time
from datetime import datetime
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.engine.calendar import tz
from app.models import Department, FarmAdAccount, FarmRequest, FarmRequestTgUser, FarmSocialAccount, User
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
from app.services.farm_accounts import create_manual_ad_account, create_manual_social_account
from app.services.farm_requests_bot import complete_request, create_request
from app.services.farm_requests_fields import (
    AD_ACCOUNT_STATUS_LABELS,
    SASHA_NEW_ISSUE_KIND_KEYS,
    format_cost,
    format_cost_input,
    is_sasha_request_kind,
    normalize_account_id,
    parse_ad_account_cards,
    validate_card_number,
    validate_completion_data,
    validate_cost,
    validate_sasha_completion_data,
    validate_single_ad_account_id,
    validate_soc_name,
    validate_tag,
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


def _synthetic_web_tg_id(tag: str, name: str = "") -> str:
    seed = (tag or name or str(time.time())).strip().lower()
    return "web:" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]


def _resolve_manual_requester(
    db: Session,
    *,
    requester_tg_id: str,
    requester_name: str,
    tag: str,
) -> tuple[str, str, str]:
    uid = (requester_tg_id or "").strip()
    clean_name = (requester_name or "").strip()[:200]
    clean_tag = (tag or "").strip()[:120]
    if uid:
        chat_id = uid
        last_req = db.scalar(
            select(FarmRequest)
            .where(FarmRequest.requester_tg_id == uid)
            .order_by(FarmRequest.created_at.desc(), FarmRequest.id.desc())
            .limit(1)
        )
        if last_req is not None:
            if not clean_name:
                clean_name = (last_req.requester_name or "").strip()[:200]
            if last_req.requester_tg_chat_id:
                chat_id = last_req.requester_tg_chat_id
        tg_user = db.get(FarmRequestTgUser, uid)
        if tg_user is not None and not clean_tag and tg_user.tag:
            clean_tag = tg_user.tag.strip()[:120]
        return uid, chat_id, clean_name or clean_tag or uid
    syn_id = _synthetic_web_tg_id(clean_tag, clean_name)
    return syn_id, syn_id, clean_name or clean_tag or syn_id


def _configured_operator_map() -> dict[str, str]:
    out: dict[str, str] = {}
    if (settings.FARM_OPERATOR_EGOR_TG_ID or "").strip():
        out[settings.FARM_OPERATOR_EGOR_TG_ID.strip()] = (settings.FARM_OPERATOR_EGOR_NAME or "Егор").strip()
    if (settings.FARM_OPERATOR_SASHA_TG_ID or "").strip():
        out[settings.FARM_OPERATOR_SASHA_TG_ID.strip()] = (settings.FARM_OPERATOR_SASHA_NAME or "Саша").strip()
    return out


def _parse_optional_date_ts(raw_date: str) -> float | None:
    text = (raw_date or "").strip()
    if not text:
        return None
    try:
        dt = datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise ValueError("Укажите корректную дату в формате ГГГГ-ММ-ДД.") from None
    zone = tz(settings.TIMEZONE)
    return datetime(dt.year, dt.month, dt.day, 12, 0, tzinfo=zone).timestamp()


def _parse_optional_spend(raw: str, label: str) -> float | None:
    text = (raw or "").strip()
    if not text:
        return None
    cleaned = re.sub(r"[$€£₽¥]", "", text).replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        val = float(cleaned)
    except ValueError:
        raise ValueError(f"Поле «{label}» должно быть числом.") from None
    if not math.isfinite(val) or val < 0:
        raise ValueError(f"Поле «{label}» должно быть неотрицательным числом.")
    return round(val, 2)


def _check_manual_access(request: Request, user: User | None, wants_json: bool):
    if _has_full_requests_access(user):
        return None
    if wants_json:
        if user is None and not has_requests_guest_access(request):
            return JSONResponse({"ok": False, "error": "Сессия истекла. Войдите снова."}, status_code=401)
        return JSONResponse({"ok": False, "error": "Недостаточно прав."}, status_code=403)
    denied = _ensure_requests_access(request, user, as_page=False)
    if denied is not None:
        return denied
    raise Forbidden()


@router.post("/requests/farm/create")
def requests_farm_create(
    request: Request,
    request_kind: str = Form("standard"),
    initial_status: str = Form("new"),
    tag: str = Form(""),
    requester_tg_id: str = Form(""),
    requester_name: str = Form(""),
    operator_tg_id: str = Form(""),
    priority: str = Form("normal"),
    consumable_type: str = Form("avtik"),
    ad_accounts_count: str = Form("1"),
    target_soc: str = Form(""),
    needs_new_soc: str = Form(""),
    social_account_id: str = Form(""),
    target_bm: str = Form(""),
    needs_new_bm: str = Form(""),
    bm_id: str = Form(""),
    tz_currency: str = Form(""),
    created_at_date: str = Form(""),
    done_soc_name: str = Form(""),
    done_soc_names: str = Form(""),
    done_bm_id: str = Form(""),
    done_bm_ids: str = Form(""),
    done_fan_page_ids: str = Form(""),
    done_cards_json: str = Form(""),
    done_cost: str = Form(""),
    done_result: str = Form(""),
    next_url: str = Form("/requests?tab=farm"),
    user: User | None = Depends(optional_user),
    db: Session = Depends(get_db),
):
    wants_json = _wants_json(request)
    denied = _check_manual_access(request, user, wants_json)
    if denied is not None:
        return denied
    safe_next = next_url if (next_url or "").startswith("/requests") else "/requests?tab=farm"

    def _err(msg: str, status_code: int = 400):
        if wants_json:
            return JSONResponse({"ok": False, "error": msg}, status_code=status_code)
        request.session["ecards_sync_msg"] = msg
        return RedirectResponse(safe_next, status_code=303)

    kind = (request_kind or "standard").strip()
    if kind == "unban":
        return _err("Тип заявки «Разбан» пока в разработке (как и в Telegram-боте).")
    if kind != "standard" and kind not in SASHA_NEW_ISSUE_KIND_KEYS:
        return _err("Неизвестный тип заявки.")

    status = (initial_status or "new").strip()
    if status not in ("new", "in_progress", "done"):
        return _err("Некорректный статус заявки.")

    try:
        ts = _parse_optional_date_ts(created_at_date) or time.time()
        clean_tag = validate_tag(tag) if (tag or "").strip() else ""
        req_uid, req_chat_id, req_name = _resolve_manual_requester(
            db,
            requester_tg_id=requester_tg_id,
            requester_name=requester_name,
            tag=clean_tag,
        )
        if not clean_tag:
            tg_user = db.get(FarmRequestTgUser, requester_tg_id.strip()) if (requester_tg_id or "").strip() else None
            if tg_user is not None and (tg_user.tag or "").strip():
                clean_tag = tg_user.tag.strip()
        if not clean_tag:
            raise ValueError("Поле «Тэг» обязательно для заполнения.")

        op_map = _configured_operator_map()
        op_id = (operator_tg_id or "").strip()
        op_name = op_map.get(op_id, op_id) if op_id else ""

        soc_id_int: int | None = None
        soc_name_val = (target_soc or "").strip()
        bm_id_val = (bm_id or "").strip()
        if (social_account_id or "").strip().isdigit():
            soc = db.get(FarmSocialAccount, int(social_account_id.strip()))
            if soc is not None:
                soc_id_int = soc.id
                if not soc_name_val:
                    soc_name_val = soc.name
                if not bm_id_val and soc.bm_id:
                    bm_id_val = soc.bm_id

        creation_data: dict = {
            "tag": clean_tag,
            "ad_accounts_count": ad_accounts_count,
            "created_by_operator": True,
            "created_by_operator_name": user.display_name if user else "Веб-интерфейс",
            "on_behalf_requester_tg_id": req_uid,
            "on_behalf_requester_name": req_name,
        }
        if op_id:
            creation_data["assigned_operator_tg_id"] = op_id
            creation_data["assigned_operator_name"] = op_name

        if kind == "standard":
            creation_data.update({
                "target_soc": soc_name_val,
                "needs_new_soc": bool(needs_new_soc in ("1", "on", "true")),
                "target_bm": (target_bm or "").strip(),
                "needs_new_bm": bool(needs_new_bm in ("1", "on", "true")),
                "consumable_type": consumable_type,
                "tz_currency": tz_currency,
                "priority": priority or "normal",
            })
        else:
            creation_data["request_kind"] = kind
            if soc_name_val:
                creation_data["target_soc"] = soc_name_val
            if bm_id_val:
                creation_data["bm_id"] = bm_id_val
            if soc_id_int is not None:
                creation_data["social_account_id"] = soc_id_int

        completion_payload: dict | None = None
        if status == "done":
            raw_cards: list = []
            if (done_cards_json or "").strip():
                try:
                    parsed_cards = json.loads(done_cards_json)
                    if isinstance(parsed_cards, list):
                        raw_cards = parsed_cards
                except ValueError:
                    raise ValueError("Некорректный формат пар «ID кабинета — номер карты».") from None
            raw_comp: dict = {
                "soc_name": done_soc_name,
                "soc_names": done_soc_names,
                "bm_id": done_bm_id or bm_id_val,
                "bm_ids": done_bm_ids,
                "fan_page_ids": done_fan_page_ids,
                "ad_account_cards": raw_cards,
                "cost": done_cost,
                "result": done_result,
            }
            if is_sasha_request_kind(kind):
                validate_sasha_completion_data(raw_comp, request_kind=kind, creation_data=creation_data)
            else:
                validate_completion_data(raw_comp)
            completion_payload = raw_comp

        req = create_request(
            db,
            queue_key=settings.FARM_REQUESTS_QUEUE_KEY,
            requester_tg_id=req_uid,
            requester_tg_chat_id=req_chat_id,
            requester_name=req_name,
            creation_data=creation_data,
            auto_take=status in ("in_progress", "done"),
            now=ts,
        )
        if status == "done" and completion_payload is not None:
            req = complete_request(
                db,
                req.id,
                operator_tg_id=op_id,
                operator_name=op_name or (user.display_name if user else ""),
                completion_data=completion_payload,
                now=ts,
            )
    except ValueError as exc:
        return _err(str(exc), 400)

    msg = f"Заявка #{req.id} успешно создана."
    if wants_json:
        return JSONResponse({"ok": True, "id": req.id, "status": req.status, "message": msg})
    request.session["ecards_sync_msg"] = msg
    return RedirectResponse(safe_next, status_code=303)


@router.post("/requests/ad-accounts/create")
def requests_ad_account_create(
    request: Request,
    account_id: str = Form(""),
    card_number: str = Form(""),
    social_account_id: str = Form(""),
    social_name: str = Form(""),
    bm_id: str = Form(""),
    requester_tg_id: str = Form(""),
    requester_name: str = Form(""),
    requester_tag: str = Form(""),
    operator_tg_id: str = Form(""),
    status: str = Form("active"),
    spend: str = Form(""),
    farm_spend: str = Form(""),
    issued_date: str = Form(""),
    next_url: str = Form("/requests?tab=farm"),
    user: User | None = Depends(optional_user),
    db: Session = Depends(get_db),
):
    wants_json = _wants_json(request)
    denied = _check_manual_access(request, user, wants_json)
    if denied is not None:
        return denied
    safe_next = next_url if (next_url or "").startswith("/requests") else "/requests?tab=farm"

    def _err(msg: str, status_code: int = 400):
        if wants_json:
            return JSONResponse({"ok": False, "error": msg}, status_code=status_code)
        request.session["ecards_sync_msg"] = msg
        return RedirectResponse(safe_next, status_code=303)

    try:
        clean_id = validate_single_ad_account_id(account_id)
        clean_card = validate_card_number(card_number) if (card_number or "").strip() else ""
        clean_status = (status or "active").strip()
        if clean_status not in AD_ACCOUNT_STATUS_LABELS:
            raise ValueError("Некорректный статус кабинета.")
        clean_spend = _parse_optional_spend(spend, "Спенд баер")
        clean_farm_spend = _parse_optional_spend(farm_spend, "Спенд фарм")
        issued_ts = _parse_optional_date_ts(issued_date)
        clean_tag = (requester_tag or "").strip()[:120]
        req_uid, _req_chat_id, req_name = _resolve_manual_requester(
            db,
            requester_tg_id=requester_tg_id,
            requester_name=requester_name,
            tag=clean_tag,
        )
        if not clean_tag and (requester_tg_id or "").strip():
            tg_user = db.get(FarmRequestTgUser, requester_tg_id.strip())
            if tg_user is not None and tg_user.tag:
                clean_tag = tg_user.tag.strip()[:120]
        op_map = _configured_operator_map()
        op_id = (operator_tg_id or "").strip() or None
        op_name = op_map.get(op_id, op_id) if op_id else ""
        soc_id_int = int(social_account_id.strip()) if (social_account_id or "").strip().isdigit() else None

        acct = create_manual_ad_account(
            db,
            account_id=clean_id,
            card_number=clean_card,
            social_account_id=soc_id_int,
            social_name=social_name,
            bm_id=bm_id,
            requester_tg_id=req_uid if (requester_tg_id or clean_tag or req_name) else "",
            requester_name=req_name,
            requester_tag=clean_tag,
            operator_tg_id=op_id,
            operator_name=op_name,
            status=clean_status,
            spend=clean_spend,
            farm_spend=clean_farm_spend,
            issued_at=issued_ts,
        )
    except ValueError as exc:
        return _err(str(exc), 400)

    msg = f"Рекламный кабинет {acct.account_id} добавлен в реестр."
    if wants_json:
        return JSONResponse({"ok": True, "id": acct.id, "account_id": acct.account_id, "message": msg})
    request.session["ecards_sync_msg"] = msg
    return RedirectResponse(safe_next, status_code=303)


@router.post("/requests/social-accounts/create")
def requests_social_account_create(
    request: Request,
    name: str = Form(""),
    bm_id: str = Form(""),
    owner_tag: str = Form(""),
    owner_tg_id: str = Form(""),
    operator_tg_id: str = Form(""),
    next_url: str = Form("/requests?tab=farm"),
    user: User | None = Depends(optional_user),
    db: Session = Depends(get_db),
):
    wants_json = _wants_json(request)
    denied = _check_manual_access(request, user, wants_json)
    if denied is not None:
        return denied
    safe_next = next_url if (next_url or "").startswith("/requests") else "/requests?tab=farm"

    def _err(msg: str, status_code: int = 400):
        if wants_json:
            return JSONResponse({"ok": False, "error": msg}, status_code=status_code)
        request.session["ecards_sync_msg"] = msg
        return RedirectResponse(safe_next, status_code=303)

    try:
        clean_name = validate_soc_name(name)
        clean_tag = (owner_tag or "").strip()[:120]
        uid = (owner_tg_id or "").strip()
        if not clean_tag and uid:
            tg_user = db.get(FarmRequestTgUser, uid)
            if tg_user is not None and tg_user.tag:
                clean_tag = tg_user.tag.strip()[:120]
        if not clean_tag:
            raise ValueError("Поле «Тэг владельца» обязательно для заполнения.")
        if not uid:
            uid = _synthetic_web_tg_id(clean_tag)
        op_map = _configured_operator_map()
        op_id = (operator_tg_id or "").strip() or None
        op_name = op_map.get(op_id, op_id) if op_id else ""

        soc = create_manual_social_account(
            db,
            name=clean_name,
            bm_id=(bm_id or "").strip(),
            owner_tg_id=uid,
            owner_tag=clean_tag,
            operator_tg_id=op_id,
            operator_name=op_name,
        )
    except ValueError as exc:
        return _err(str(exc), 400)

    msg = f"Соц «{soc.name}» сохранён."
    if wants_json:
        return JSONResponse({"ok": True, "id": soc.id, "name": soc.name, "message": msg})
    request.session["ecards_sync_msg"] = msg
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
