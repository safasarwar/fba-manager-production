"""Database engine, sessions, and the mock/live data-mode lock."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Connection, DateTime, Engine, create_engine, event, inspect, select, text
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


class SchemaTooNewError(RuntimeError):
    """The database was migrated by a newer release than this code (e.g. after a rollback)."""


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
    """
    from app import models  # noqa: F401  (register tables)

    is_new = not inspect(engine).has_table("app_meta")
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
        row = session.get(models.AppMeta, "schema_version")
        if row is None:
            # New database: create_all already built the latest schema. Existing database from
            # before versioning: it is at the baseline.
            version = LATEST_SCHEMA_VERSION if is_new else 1
            row = models.AppMeta(key="schema_version", value=str(version))
            session.add(row)
            session.commit()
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
    if db_file is not None and backup_dir is not None:
        backup_database(db_file, backup_dir,
                        label=f"pre-migration-v{version}-to-v{LATEST_SCHEMA_VERSION}")
    for number, description, migrate in pending:
        with engine.begin() as conn:
            migrate(conn)
            conn.execute(text("update app_meta set value = :v where key = 'schema_version'"),
                         {"v": str(number)})
        logging.getLogger("fba.db").info("applied migration %d: %s", number, description)
