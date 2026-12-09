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

ATTACHMENT_DEPARTMENT = "finance"
UPLOAD_DIR = Path("data/uploads") / ATTACHMENT_DEPARTMENT
UPLOAD_PREFIX = f"/uploads/{ATTACHMENT_DEPARTMENT}/"


def attachment_upload(filename: str) -> tuple[Path, str, str]:
    # Browser filenames can come from Windows even when the server runs on Linux.
    name = PurePosixPath(filename.replace("\\", "/")).name
    name = re.sub(r'[\x00-\x1f\x7f<>:"|?*]', "_", name).strip(". ") or "attachment"
    saved_name = f"{uuid.uuid4().hex[:10]}_{name}"
    return UPLOAD_DIR / saved_name, UPLOAD_PREFIX + quote(saved_name), name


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
    if not url.startswith(UPLOAD_PREFIX):
        return None
    name = unquote(url[len(UPLOAD_PREFIX):])
    if _LOCAL_NAME.fullmatch(name) is None:
        return None
    path = (UPLOAD_DIR / name).resolve()
    try:
        path.relative_to(UPLOAD_DIR.resolve())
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
