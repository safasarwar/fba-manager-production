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
def _seed_emergency_stop(conn: Connection, reason: str) -> None:
    conn.execute(Base.metadata.tables["emergency_stop"].insert().values(
        id=1, active=False, reason=reason, changed_by="system", changed_at=utcnow(), version=0))


def _migrate_v4(conn: Connection) -> None:
    """Emergency stop, notification outbox, price-operation records. The stop row is written
    ("off") only when the table does not exist yet: a database from before the stop never had
    one. An existing table - even an empty one - is left as it is (missing row = STOPPED)."""
    if "emergency_stop" not in set(inspect(conn).get_table_names()):
        Base.metadata.tables["emergency_stop"].create(conn)
        _seed_emergency_stop(conn, "created by migration 4: this database predates the stop")
    for table in ("notification_outbox", "price_operations"):
        Base.metadata.tables[table].create(conn, checkfirst=True)


MIGRATIONS: list[tuple[int, str, Callable[[Connection], None]]] = [
    (1, "baseline schema (release 0.1.x)", lambda conn: None),
    (2, "job_runs.lock_owner (abandoned-run recovery)",
     _add_column("job_runs", "lock_owner", "VARCHAR(64)")),
    (3, "api_rate_limits (rate limits shared between processes)", _create_table("api_rate_limits")),
    (4, "emergency_stop, notification_outbox, price_operations (S1/S2 safety state)",
     _migrate_v4),
]
LATEST_SCHEMA_VERSION = MIGRATIONS[-1][0]
# Tables that only a NEW database or a migration may create. For an existing database, create_all
# skips them: a missing emergency_stop table must stay missing (it blocks every mutation) rather
# than come back as an empty, "unknown" one or - worse - as "off".
MIGRATION_OWNED_TABLES = frozenset({"emergency_stop"})


class SchemaInvalidError(RuntimeError):
    """The schema version stamp is not a number: the database cannot be trusted."""


def _has_later_schema(engine: Engine) -> bool:
    """Signs of schema v2+ that only a migration adds to an existing database (create_all never
    alters an existing table): job_runs.lock_owner (v2)."""
    insp = inspect(engine)
    return (insp.has_table("job_runs")
            and "lock_owner" in {c["name"] for c in insp.get_columns("job_runs")})


def _latest_version() -> int:
    return MIGRATIONS[-1][0]  # read at call time (tests and future releases patch MIGRATIONS)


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
        latest = _latest_version()
        if session.get(models.AppMeta, "schema_version") is None and _has_later_schema(engine):
            # Unstamped is legitimate only for a release-0.1 (baseline) database. One that
            # already has later-schema features lost its stamp: treating it as v1 would re-run
            # migrations - and could seed the emergency stop "off". Refuse instead.
            raise SchemaInvalidError(
                "The database has no schema version stamp but contains schema from a later "
                "release; refusing to open it. Restore a verified backup.")
        row = _stamp(session, models.AppMeta, "schema_version",
                     str(latest if is_new else 1))
        try:
            version = int(row.value)
        except (TypeError, ValueError):
            raise SchemaInvalidError(
                f"The database's schema version stamp {row.value!r} is not a number; refusing "
                "to open it. Restore a verified backup.") from None
        if version < 1:
            raise SchemaInvalidError(f"The database's schema version {version} is not valid; "
                                     "refusing to open it. Restore a verified backup.")

    if version > latest:
        # Also what stops an OLDER release from writing to the marketplace without the safety
        # state (emergency stop, operation records) a newer release relies on.
        raise SchemaTooNewError(
            f"Database schema version {version} is newer than this release supports "
            f"({latest}). Deploy the newer release or restore a matching backup.")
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
                                 label=f"pre-migration-v{version}-to-v{latest}")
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
    several processes starting at once cannot race ("table already exists").

    Whether the database is NEW is decided inside that transaction (no app_meta yet), so exactly
    one process seeds it. Only a new database gets MIGRATION_OWNED_TABLES here - with the
    emergency stop "off", the true state of a database that never existed. For an existing
    database they come only from migrations; a missing one is never recreated here."""
    with _exclusive(engine) as conn:
        existing = set(inspect(conn).get_table_names())
        new_database = "app_meta" not in existing
        for table in Base.metadata.sorted_tables:
            if table.name in MIGRATION_OWNED_TABLES and not new_database:
                continue
            conn.execute(CreateTable(table, if_not_exists=True))
            for index in table.indexes:
                conn.execute(CreateIndex(index, if_not_exists=True))
        if new_database:
            _seed_emergency_stop(conn, None)
            # Stamped in the same transaction: no other process can ever see this database
            # without its version (and mistake it for an unversioned legacy one).
            conn.execute(text("insert into app_meta (key, value) values ('schema_version', :v)"),
                         {"v": str(_latest_version())})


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
