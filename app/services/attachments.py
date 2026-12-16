"""Reusable attachments for regular task submissions, scoped to their original author."""
import re
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.engine import Task, generate_tasks, shift_month
from app.models import MonthRecord, TaskSubmission
from app.services.months import rules_of

UPLOAD_ROOT = Path("data/uploads")
# Files saved while attachments existed only for finance stay at this location.
UPLOAD_DIR = UPLOAD_ROOT / "finance"
UPLOAD_PREFIX = "/uploads/finance/"
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,59}$")


def attachment_upload(department_slug: str, filename: str) -> tuple[Path, str, str]:
    if _SLUG.fullmatch(department_slug) is None:
        raise ValueError("Некорректный отдел для вложения.")
    # Browser filenames can come from Windows even when the server runs on Linux.
    name = PurePosixPath(filename.replace("\\", "/")).name
    name = re.sub(r'[\x00-\x1f\x7f<>:"|?*]', "_", name).strip(". ") or "attachment"
    saved_name = f"{uuid.uuid4().hex[:10]}_{name}"
    return UPLOAD_ROOT / department_slug / saved_name, f"/uploads/{department_slug}/{quote(saved_name)}", name


@dataclass(frozen=True)
class PreparedAttachment:
    url: str | None
    name: str | None
    path: Path | None
    contents: bytes


def prepare_attachment(department_slug: str, filename: str | None, contents: bytes, url: str) -> PreparedAttachment:
    """A chosen file wins over a link. An empty choice means no attachment."""
    if contents:
        path, stored, name = attachment_upload(department_slug, (filename or "attachment")[:180])
        return PreparedAttachment(stored, name[:300], path, contents)
    link = (url or "").strip()
    if not link:
        return PreparedAttachment(None, None, None, b"")
    if not is_document_url(link):
        raise ValueError("Введите действительную ссылку на документ (http:// или https://).")
    host = urlsplit(link).hostname or ""
    name = "Google Таблица" if host == "docs.google.com" else "Ссылка на документ"
    return PreparedAttachment(link, name, None, b"")


def write_attachment(prepared: PreparedAttachment) -> None:
    if prepared.path is None:
        return
    prepared.path.parent.mkdir(parents=True, exist_ok=True)
    with prepared.path.open("xb") as stream:
        stream.write(prepared.contents)


def is_document_url(value: str) -> bool:
    if len(value) > 1000 or any(c.isspace() or ord(c) < 32 or c == "\\" for c in value):
        return False
    try:
        url = urlsplit(value)
        return url.scheme in ("http", "https") and bool(url.hostname) and url.port != 0
    except ValueError:
        return False


_LOCAL_NAME = re.compile(r"[a-f0-9]{10}_[^/\\\x00-\x1f]+")


def local_attachment_path(url: str) -> Path | None:
    """Path of a file this app stored, or None for links and anything outside the upload folder."""
    prefix = "/uploads/"
    if not url.startswith(prefix):
        return None
    parts = unquote(url[len(prefix):]).split("/")
    if len(parts) != 2:
        return None
    slug, name = parts
    if _SLUG.fullmatch(slug) is None or _LOCAL_NAME.fullmatch(name) is None:
        return None
    root = (UPLOAD_ROOT / slug).resolve()
    path = (root / name).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return None
    return path


def _is_saved_attachment(url: str) -> bool:
    if is_document_url(url):
        return True
    return local_attachment_path(url) is not None


def _template_key(task: Task) -> str:
    return task.id.split(":", 2)[2]


@dataclass(frozen=True)
class AttachmentSource:
    submission: TaskSubmission
    task: Task


@dataclass(frozen=True)
class AttachmentChoice:
    source: AttachmentSource
    preselected: bool


class AttachmentHistory:
    def __init__(self, db: Session, rec: MonthRecord, user_id: int, tasks: list[Task]):
        self.current = rec.month
        self.schedules = {rec.month: {task.id: task for task in tasks}}
        self.sources: list[AttachmentSource] = []
        self.by_occurrence: dict[tuple[str, str], AttachmentSource] = {}
        rows = db.execute(
            select(TaskSubmission, MonthRecord)
            .join(MonthRecord, TaskSubmission.month_id == MonthRecord.id)
            .where(MonthRecord.department_id == rec.department_id, MonthRecord.month <= rec.month,
                   TaskSubmission.user_id == user_id, TaskSubmission.attachment_url.is_not(None))
            .order_by(TaskSubmission.at.desc(), TaskSubmission.id.desc())
        )
        for sub, month in rows:
            if not _is_saved_attachment(sub.attachment_url):
                continue
            if month.month not in self.schedules:
                try:
                    schedule = generate_tasks(month.month, rules_of(month), month.start_date)
                except ValueError:
                    schedule = []  # An invalid historical snapshot must not block submissions.
                self.schedules[month.month] = {task.id: task for task in schedule}
            if task := self.schedules[month.month].get(sub.task_id):
                source = AttachmentSource(sub, task)
                self.sources.append(source)
                self.by_occurrence[month.month, task.id] = source

    def choice_for(self, target: Task) -> AttachmentChoice | None:
        key = _template_key(target)
        if target.id.startswith("daily:"):
            for month in (self.current, shift_month(self.current, -1)):
                previous = max(
                    (task for task in self.schedules.get(month, {}).values()
                     if task.date < target.date and task.id.startswith("daily:") and _template_key(task) == key),
                    key=lambda task: task.date, default=None,
                )
                if previous:
                    if source := self.by_occurrence.get((month, previous.id)):
                        return AttachmentChoice(source, preselected=True)
                    break  # A skipped/unattached occurrence breaks automatic carry-over.
        for source in self.sources:
            if source.task.date <= target.date and _template_key(source.task) != key:
                return AttachmentChoice(source, preselected=False)
        return None
