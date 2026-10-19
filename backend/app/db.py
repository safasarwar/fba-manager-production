"""Database engine, sessions, and the mock/live data-mode lock."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import DateTime, Engine, create_engine, event, select
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.types import TypeDecorator


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator):
    """Stores naive UTC, always returns timezone-aware UTC datetimes."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("Naive datetimes are not allowed; use timezone-aware UTC")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=UTC)


class Base(DeclarativeBase):
    pass


class DataModeMismatchError(RuntimeError):
    """The database was created for a different APP_MODE (prevents mixing mock and live data)."""


def make_engine(url: str) -> Engine:
    is_sqlite = url.startswith("sqlite")
    if is_sqlite and ":memory:" not in url:
        Path(url.split("sqlite:///", 1)[1]).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        url, connect_args={"check_same_thread": False, "timeout": 15} if is_sqlite else {}
    )
    if is_sqlite:

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=15000")
            cur.close()

    return engine


def make_session_factory(engine: Engine) -> sessionmaker:
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


def init_db(engine: Engine, data_mode: str) -> None:
    """Create tables and pin the database to a data mode. Refuses to open a DB of the other mode."""
    from app import models  # noqa: F401  (register tables)

    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        meta = session.scalar(select(models.AppMeta).where(models.AppMeta.key == "data_mode"))
        if meta is None:
            session.add(models.AppMeta(key="data_mode", value=data_mode))
            session.commit()
        elif meta.value != data_mode:
            raise DataModeMismatchError(
                f"Database was created in '{meta.value}' mode but APP_MODE is '{data_mode}'. "
                "Use a separate DATABASE_URL per mode."
            )
