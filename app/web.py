import re
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.engine.calendar import month_name, parse_ts, tz
from app.engine.schema import fmt_num
from app.services.rules_edit import format_errors, rule_label
from app.services.visuals import GOOD as SCORE_GOOD, WARN as SCORE_WARN

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

ROLE_LABELS = {"admin": "Администратор", "founder": "Фаундер", "employee": "Сотрудник", "viewer": "Наблюдатель"}
STATUS_LABELS = {"pending": "Ожидает подтверждения", "active": "Активен", "disabled": "Отключён"}
TASK_STATUS = {"pending": "Ожидается", "overdue": "Просрочено", "done": "Сдано", "violation": "Нарушение",
               "awaiting": "На проверке"}
ACTION_LABELS = {
    "create_month": "Месяц открыт", "submit": "Сдача задачи", "issue_add": "Замечание добавлено",
    "issue_void": "Замечание отменено", "issue_repeat": "Отметка повтора", "analysis": "Разбор замечания",
    "metrics": "Показатели изменены", "close": "Месяц закрыт", "reopen": "Месяц открыт повторно",
    "start_date": "Начало учёта изменено",
    "rules_month": "Правила месяца изменены", "rules_template": "Шаблон правил изменён",
    "rules_confirm": "Правила подтверждены",
    "department_create": "Отдел создан", "department_update": "Отдел изменён",
    "department_archive": "Отдел в архиве", "department_restore": "Отдел восстановлен",
    "review_accept": "Задача принята", "review_decline": "Задача возвращена сотруднику",
    "custom_task_add": "Задача фаундера создана", "custom_task_edit": "Задача фаундера изменена",
    "custom_task_delete": "Задача фаундера удалена", "custom_task_submit": "Задача фаундера сдана",
    "custom_task_autoaccept": "Задача фаундера сдана", "custom_task_start": "Задача фаундера взята в работу",
    "custom_task_accept": "Задача фаундера принята", "custom_task_decline": "Задача фаундера возвращена",
    "custom_task_comment": "Комментарий фаундера к задаче",
    "strategic_add": "Стратегическая задача создана", "strategic_edit": "Стратегическая задача изменена",
    "strategic_delete": "Стратегическая задача удалена", "strategic_status": "Статус стратегической задачи",
    "strategic_comment": "Комментарий к стратегической задаче",
    "work_item_add": "Сотрудник описал текущую работу", "work_item_edit": "Описание работы изменено",
    "work_item_status": "Статус своей задачи", "work_item_delete": "Своя задача удалена",
    "work_item_assign": "Задача фаундера поставлена", "work_item_submit": "Задача фаундера сдана",
    "work_item_decline": "Задача фаундера возвращена", "work_item_comment": "Комментарий фаундера к задаче",
    "blocker_create": "Блокер добавлен", "blocker_update": "Блокер изменён",
    "blocker_delete": "Блокер удалён", "blocker_approve": "Блокер подтверждён",
    "blocker_unapprove": "Подтверждение блокера снято",
}


def _msk(value) -> str:
    if not value:
        return "—"
    try:
        return parse_ts(value).astimezone(tz("Europe/Moscow")).strftime("%d.%m.%Y %H:%M")
    except (TypeError, ValueError):
        return str(value)


def _plain(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _dur(seconds) -> str:
    """Format a duration in seconds concisely for Russian UI labels."""
    if seconds is None:
        return "—"
    try:
        total = max(0, int(round(float(seconds))))
    except (TypeError, ValueError):
        return "—"
    if total < 60:
        return "<1 мин" if total > 0 else "0 мин"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} мин"
    hours, rem_min = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} ч {rem_min} мин" if rem_min else f"{hours} ч"
    days, rem_hours = divmod(hours, 24)
    return f"{days} д {rem_hours} ч" if rem_hours else f"{days} д"


templates.env.globals.update(ROLE_LABELS=ROLE_LABELS, STATUS_LABELS=STATUS_LABELS, TASK_STATUS=TASK_STATUS,
                             ACTION_LABELS=ACTION_LABELS, SCORE_GOOD=SCORE_GOOD, SCORE_WARN=SCORE_WARN,
                             rule_label=rule_label)


def _md(text) -> Markup:
    s = str(escape(text or ""))
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    return Markup(s)


def _analysis_md(text) -> Markup:
    """Escape analysis text, keep bold, and turn workspace Slack deep links into Open links."""
    s = str(_md(text))
    team = re.escape(settings.SLACK_TEAM_ID)
    pattern = re.compile(
        rf"slack://channel\?team={team}&amp;id=([A-Z0-9]+)&amp;message=([0-9.]+)"
    )

    def repl(match: re.Match[str]) -> str:
        href = (
            f"slack://channel?team={settings.SLACK_TEAM_ID}"
            f"&id={match.group(1)}&message={match.group(2)}"
        )
        return (
            f'<a href="{escape(href)}" target="_blank" rel="noopener">Открыть</a>'
        )

    return Markup(pattern.sub(repl, s))


templates.env.filters.update(num=fmt_num, msk=_msk, plain=_plain, md=_md, analysis_md=_analysis_md,
                             month_name=month_name, dur=_dur)


async def form_dict(request: Request) -> dict[str, str]:
    form = await request.form()
    return {k: v for k, v in form.items() if isinstance(v, str)}


async def read_task_form(request: Request) -> tuple[dict[str, str], str | None, bytes]:
    """Text fields plus an optional uploaded file from the task form."""
    form = await request.form()
    fields = {k: v for k, v in form.items() if isinstance(v, str)}
    upload = form.get("attachment_file")
    filename = getattr(upload, "filename", None)
    contents = await upload.read() if filename else b""
    return fields, filename or None, contents


def run_with_attachment(request: Request, db: Session, dept_slug: str, filename: str | None,
                        contents: bytes, url: str, create, ok_msg: str) -> bool:
    """Save a file or a link, then create the task. A failed create removes the new file."""
    from app.services.attachments import prepare_attachment, write_attachment

    def run():
        prepared = prepare_attachment(dept_slug, filename, contents, url)
        try:
            write_attachment(prepared)
            create(prepared.url, prepared.name)
        except Exception:
            if prepared.path is not None:
                prepared.path.unlink(missing_ok=True)
            raise

    return run_action(request, db, run, ok_msg)


def form_int(form: dict[str, str], key: str = "revision") -> int | None:
    try:
        return int(form.get(key, ""))
    except ValueError:
        return None


def flash(request: Request, msg: str, kind: str = "ok") -> None:
    request.session["flash"] = [*request.session.get("flash", []), {"msg": msg, "kind": kind}]


def remember_admin_view(request: Request, user, mode: str, dept: str | None = None) -> None:
    """Remember whether an admin is previewing the product as a founder or as an employee."""
    if not getattr(user, "is_admin", False) or request.session.get("imp_by"):
        return
    request.session["view_as"] = mode
    if dept:
        request.session["view_dept"] = dept


def viewing_as_employee(request: Request, user) -> bool:
    if getattr(user, "role", None) == "employee":
        return True
    return bool(getattr(user, "is_admin", False) and not request.session.get("imp_by")
                and request.session.get("view_as") == "employee")


def render(request: Request, name: str, *, status_code: int = 200, **ctx):
    ctx.setdefault("user", getattr(request.state, "user", None))
    ctx["unread"] = getattr(request.state, "unread", 0)
    ctx["flashes"] = request.session.pop("flash", [])
    ctx["impersonating"] = bool(request.session.get("imp_by"))
    user = ctx["user"]
    ctx["employee_view"] = bool(user and user.is_admin and not ctx["impersonating"]
                                and request.session.get("view_as") == "employee")
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def run_action(request: Request, db: Session, fn, ok_msg: str) -> bool:
    try:
        fn()
    except ValidationError as e:
        db.rollback()
        flash(request, "Правила не прошли проверку: " + format_errors(e), "error")
        return False
    except IntegrityError:
        db.rollback()
        flash(request, "Данные уже изменены. Обновите страницу и повторите.", "error")
        return False
    except ValueError as e:
        db.rollback()
        flash(request, str(e), "error")
        return False
    flash(request, ok_msg)
    return True

