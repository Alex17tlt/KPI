"""Admin-only department management: create from a type, rename, archive / restore (no hard delete).
Parameters (salary, rates, norms, weights) are edited afterwards in the existing rules editor."""
import re

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit import log_action
from app.db import get_db
from app.models import Department, RuleVersion, User
from app.rules import SALARY_CURRENCIES, TEMPLATE_TYPES, build_rules
from app.security import require_admin
from app.services.departments import list_departments
from app.services.farm_requests_fields import REQUEST_QUEUES
from app.web import flash, render

router = APIRouter(prefix="/admin")

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,59}$")
_TRANSLIT = dict(zip("абвгдежзийклмнопрстуфхцчшщыэюя",
                     ["a", "b", "v", "g", "d", "e", "zh", "z", "i", "i", "k", "l", "m", "n", "o", "p", "r", "s",
                      "t", "u", "f", "h", "c", "ch", "sh", "sch", "y", "e", "yu", "ya"]))


def slugify(name: str) -> str:
    """'Разработка ПО' -> 'razrabotka-po'. Falls back to 'dept' when nothing usable remains."""
    out = "".join(_TRANSLIT.get(ch, ch) for ch in name.lower().replace("ь", "").replace("ъ", ""))
    out = re.sub(r"[^a-z0-9]+", "-", out).strip("-")[:60].strip("-")
    return out or "dept"


def _unique_slug(db: Session, base: str) -> str:
    slug, n = base, 2
    while db.scalar(select(Department.id).where(Department.slug == slug)):
        suffix = f"-{n}"
        slug, n = base[:60 - len(suffix)] + suffix, n + 1
    return slug


def _number(raw: str) -> float:
    s = (raw or "").strip().replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        v = float(s)
    except ValueError:
        raise ValueError("Оклад: нужно число.") from None
    if v != v or v in (float("inf"), float("-inf")) or v < 0:
        raise ValueError("Оклад: нужно неотрицательное число.")
    return round(v, 2)


def _dept(db: Session, dept_id: int) -> Department:
    d = db.get(Department, dept_id)
    if d is None:
        raise HTTPException(404, "Отдел не найден")
    return d


def _back():
    return RedirectResponse("/admin/departments", status_code=303)


@router.get("/departments")
def departments_page(request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    depts = list_departments(db, only_active=False)
    members = dict(db.execute(select(User.department_id, func.count(User.id))
                              .where(User.department_id.is_not(None)).group_by(User.department_id)).all())
    type_titles = {t["key"]: t["title"] for t in TEMPLATE_TYPES}
    return render(request, "admin/departments.html", depts=depts, members=members, types=TEMPLATE_TYPES,
                  currencies=SALARY_CURRENCIES, type_titles=type_titles, request_queues=REQUEST_QUEUES)


def _clean_queue_key(raw: str) -> str | None:
    key = (raw or "").strip()
    if not key:
        return None
    allowed = {k for k, _ in REQUEST_QUEUES}
    if key not in allowed:
        raise ValueError("Неизвестная очередь заявок.")
    return key


@router.post("/departments")
def create_department(request: Request, name: str = Form(...), kpi_holder: str = Form(""),
                      description: str = Form(""), type: str = Form(...), salary: str = Form("0"),
                      salary_currency: str = Form("₽"), slug: str = Form(""),
                      request_queue_key: str = Form(""),
                      admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    name = name.strip()
    try:
        if not name or len(name) > 200:
            raise ValueError("Название: от 1 до 200 символов.")
        slug = slug.strip().lower()
        if slug and not SLUG_RE.match(slug):
            raise ValueError("Адрес: латинские буквы, цифры и дефис (до 60 символов).")
        if slug and db.scalar(select(Department.id).where(Department.slug == slug)):
            raise ValueError("Отдел с таким адресом уже есть.")
        slug = slug or _unique_slug(db, slugify(name))
        queue_key = _clean_queue_key(request_queue_key)
        rules = build_rules(type, name, _number(salary), salary_currency)
    except ValueError as e:
        flash(request, str(e), "error")
        return _back()
    data = rules.model_dump(mode="json")
    dept = Department(slug=slug, name=name, description=description.strip()[:2000],
                      kpi_holder=kpi_holder.strip()[:200], rules_json=data, rules_version=1,
                      request_queue_key=queue_key)
    db.add(dept)
    db.flush()
    db.add(RuleVersion(department_id=dept.id, version=1, rules_json=data, source="manual",
                       reason=f"Отдел создан администратором (тип: {type})", created_by_id=admin.id))
    log_action(db, "department_create", admin, department_id=dept.id, details={"slug": slug, "type": type})
    db.commit()
    flash(request, f"Отдел «{name}» создан. Откройте месяц и при необходимости настройте правила.")
    return RedirectResponse(f"/d/{slug}", status_code=303)


@router.post("/departments/{dept_id}")
def update_department(request: Request, dept_id: int, name: str = Form(...), kpi_holder: str = Form(""),
                      description: str = Form(""), request_queue_key: str = Form(""),
                      admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    d = _dept(db, dept_id)
    name = name.strip()
    if not name or len(name) > 200:
        flash(request, "Название: от 1 до 200 символов.", "error")
        return _back()
    try:
        queue_key = _clean_queue_key(request_queue_key)
    except ValueError as e:
        flash(request, str(e), "error")
        return _back()
    before = {"name": d.name, "kpi_holder": d.kpi_holder, "description": d.description,
              "request_queue_key": d.request_queue_key}
    d.name, d.kpi_holder, d.description = name, kpi_holder.strip()[:200], description.strip()[:2000]
    d.request_queue_key = queue_key
    after = {"name": d.name, "kpi_holder": d.kpi_holder, "description": d.description,
             "request_queue_key": d.request_queue_key}
    if before != after:
        log_action(db, "department_update", admin, department_id=d.id, details={"before": before, "after": after})
        db.commit()
        flash(request, f"Отдел «{d.name}» сохранён.")
    return _back()


@router.post("/departments/{dept_id}/archive")
def archive_department(request: Request, dept_id: int, admin: User = Depends(require_admin),
                       db: Session = Depends(get_db)):
    d = _dept(db, dept_id)
    if d.active:
        d.active = False
        log_action(db, "department_archive", admin, department_id=d.id)
        db.commit()
        flash(request, f"Отдел «{d.name}» перенесён в архив. Данные сохранены, отдел можно восстановить.")
    return _back()


@router.post("/departments/{dept_id}/restore")
def restore_department(request: Request, dept_id: int, admin: User = Depends(require_admin),
                       db: Session = Depends(get_db)):
    d = _dept(db, dept_id)
    if not d.active:
        d.active = True
        log_action(db, "department_restore", admin, department_id=d.id)
        db.commit()
        flash(request, f"Отдел «{d.name}» восстановлен.")
    return _back()
