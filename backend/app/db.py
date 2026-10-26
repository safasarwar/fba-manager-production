"""Database engine, sessions, and the mock/live data-mode lock."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Connection, DateTime, Engine, create_engine, event, inspect, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.schema import CreateIndex, CreateTable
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


# How long a connection waits for another connection's write lock before failing with
# "database is locked" (see DatabaseBusy in app/jobs/runner.py).
BUSY_TIMEOUT_SECONDS = 15


def _enable_wal(dbapi_conn) -> None:
    """WAL persists in the database file, so this only changes something the very first time.
    Switching needs an exclusive lock, and SQLite answers "locked" AT ONCE (no busy wait) if
    another connection is doing the same - e.g. API server and scheduler starting together on a
    new database. Retry briefly, bounded by the busy timeout."""
    cur = dbapi_conn.cursor()
    try:
        if cur.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
            return
        deadline = time.monotonic() + BUSY_TIMEOUT_SECONDS
        while True:
            try:
                cur.execute("PRAGMA journal_mode=WAL")
                return
            except sqlite3.OperationalError as e:
                if "locked" not in str(e) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    finally:
        cur.close()


def make_engine(url: str) -> Engine:
    is_sqlite = url.startswith("sqlite")
    if is_sqlite and ":memory:" not in url:
        Path(url.split("sqlite:///", 1)[1]).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        url, connect_args={"check_same_thread": False, "timeout": BUSY_TIMEOUT_SECONDS}
        if is_sqlite else {}
    )
    if is_sqlite:

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):
            cur = dbapi_conn.cursor()
            cur.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_SECONDS * 1000}")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()
            _enable_wal(dbapi_conn)

    return engine


def make_session_factory(engine: Engine) -> sessionmaker:
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


class SchemaTooNewError(RuntimeError):
    """The database was migrated by a newer release than this code (e.g. after a rollback)."""


class MigrationError(RuntimeError):
    """A schema migration failed. Its transaction was rolled back, so the database is still at
    the previous version; the message names the pre-migration backup."""


def _add_column(table: str, column: str, ddl_type: str) -> Callable[[Connection], None]:
    def migrate(conn: Connection) -> None:
        if column not in {c["name"] for c in inspect(conn).get_columns(table)}:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))
    return migrate


def _create_table(table: str) -> Callable[[Connection], None]:
    def migrate(conn: Connection) -> None:  # idempotent: create_all may already have made it
        Base.metadata.tables[table].create(conn, checkfirst=True)
    return migrate


# Ordered schema migrations: (version, description, fn(connection)). Version 1 is the baseline
# schema created by `create_all` up to release 0.1.x. To change the schema later: append
# (N, "...", fn) where fn issues ALTER TABLE / data fixes against an EXISTING database; new
# databases get the latest schema from create_all and are stamped with the latest version.
MIGRATIONS: list[tuple[int, str, Callable[[Connection], None]]] = [
    (1, "baseline schema (release 0.1.x)", lambda conn: None),
    (2, "job_runs.lock_owner (abandoned-run recovery)",
     _add_column("job_runs", "lock_owner", "VARCHAR(64)")),
    (3, "api_rate_limits (rate limits shared between processes)", _create_table("api_rate_limits")),
]
LATEST_SCHEMA_VERSION = MIGRATIONS[-1][0]


def init_db(engine: Engine, data_mode: str, backup_dir: Path | None = None) -> None:
    """Create tables, pin the database to a data mode and apply pending schema migrations.

    * Refuses to open a database of the other mode (mock vs live).
    * Refuses to open a database whose schema is newer than this code (rollback protection).
    * Before migrating an existing SQLite database, writes a verified backup to backup_dir.
    * Safe when several processes (API server, scheduler, CLI) open the same database at the same
      moment: table creation, stamping and each migration tolerate another process having done
      the same step first. A genuine migration failure raises MigrationError.
    """
    from app import models  # noqa: F401  (register tables)

    is_new = not inspect(engine).has_table("app_meta")
    _create_all(engine)
    with sessionmaker(bind=engine)() as session:
        meta = _stamp(session, models.AppMeta, "data_mode", data_mode)
        if meta.value != data_mode:
            raise DataModeMismatchError(
                f"Database was created in '{meta.value}' mode but APP_MODE is '{data_mode}'. "
                "Use a separate DATABASE_URL per mode."
            )
        # New database: create_all already built the latest schema. Existing database from
        # before versioning: it is at the baseline.
        row = _stamp(session, models.AppMeta, "schema_version",
                     str(LATEST_SCHEMA_VERSION if is_new else 1))
        version = int(row.value)

    if version > LATEST_SCHEMA_VERSION:
        raise SchemaTooNewError(
            f"Database schema version {version} is newer than this release supports "
            f"({LATEST_SCHEMA_VERSION}). Deploy the newer release or restore a matching backup.")
    pending = [m for m in MIGRATIONS if m[0] > version]
    if not pending:
        return

    from app.backup import backup_database

    # engine.url.database is the real file path (str(engine.url) percent-encodes "C:" etc.)
    database = engine.url.database
    db_file = (Path(database) if engine.url.get_backend_name() == "sqlite"
               and database not in (None, "", ":memory:") else None)
    backup = None
    if db_file is not None and backup_dir is not None:
        backup = backup_database(db_file, backup_dir,
                                 label=f"pre-migration-v{version}-to-v{LATEST_SCHEMA_VERSION}")
    log = logging.getLogger("fba.db")
    for number, description, migrate in pending:
        try:
            with _exclusive(engine) as conn:  # one migrating process at a time; DDL rolls back
                if _schema_version(conn) >= number:  # another process applied it meanwhile
                    continue
                migrate(conn)
                conn.execute(text("update app_meta set value = :v where key = 'schema_version'"),
                             {"v": str(number)})
        except SQLAlchemyError as e:
            with engine.connect() as conn:
                now_at = _schema_version(conn)
            if now_at >= number:  # e.g. "duplicate column": another process won the race
                log.info("migration %d was applied by another process", number)
                continue
            raise MigrationError(
                f"Migration {number} ({description}) failed: {type(e).__name__}: "
                f"{getattr(e, 'orig', e)}. It was rolled back; the database is still at schema "
                f"version {now_at}. Pre-migration backup: {backup or 'none (not SQLite)'}. "
                "Fix the cause and start again, or restore the backup with "
                "`python -m app.cli restore-db <backup> --yes` while the app is stopped."
            ) from e
        log.info("applied migration %d: %s", number, description)


def _schema_version(conn: Connection) -> int:
    value = conn.execute(text("select value from app_meta where key = 'schema_version'")).scalar()
    return int(value) if value is not None else 0


@contextmanager
def _exclusive(engine: Engine) -> Iterator[Connection]:
    """A connection inside ONE transaction that commits on success and rolls back on error.

    On SQLite this is an explicit BEGIN IMMEDIATE: the Python sqlite3 driver otherwise
    autocommits DDL (CREATE / ALTER TABLE run outside any transaction), so a failed migration
    could leave half-applied schema changes behind. IMMEDIATE also takes the write lock at once,
    so concurrent starts queue here (bounded by the busy timeout) instead of racing."""
    with engine.connect() as conn:
        if engine.url.get_backend_name() == "sqlite":
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def _create_all(engine: Engine) -> None:
    """Create missing tables and indexes in one serialised transaction (IF NOT EXISTS), so
    several processes starting at once cannot race ("table already exists")."""
    with _exclusive(engine) as conn:
        for table in Base.metadata.sorted_tables:
            conn.execute(CreateTable(table, if_not_exists=True))
            for index in table.indexes:
                conn.execute(CreateIndex(index, if_not_exists=True))


def _stamp(session, model, key: str, value: str):
    """Insert app_meta[key] if missing; if another process inserted it first, use theirs."""
    row = session.get(model, key)
    if row is None:
        session.add(model(key=key, value=value))
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
        row = session.get(model, key)
    return row
