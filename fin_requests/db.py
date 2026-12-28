from __future__ import annotations

from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from fin_requests.config import settings


class FinBase(DeclarativeBase):
    """Separate DeclarativeBase for clean isolation now and easy merge into app.db.Base later."""


def make_engine(url: str | None = None) -> Engine:
    db_url = url or settings.database_url
    kwargs: dict = {}
    if db_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        raw_path = db_url.split("sqlite:///", 1)[-1]
        if raw_path and raw_path != ":memory:":
            Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
    eng = create_engine(db_url, **kwargs)
    if db_url.startswith("sqlite"):
        @event.listens_for(eng, "connect")
        def _pragmas(dbapi_conn, _record):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.close()
    return eng


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db(target_engine: Engine | None = None) -> None:
    from fin_requests import models  # noqa: F401  (registers all fin_* tables)

    FinBase.metadata.create_all(target_engine or engine)


def get_session() -> Session:
    return SessionLocal()
