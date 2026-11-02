"""Consistent SQLite backups and verified, in-place restores.

Backups use SQLite's online backup API, so they are consistent even while the app is running and
include data still held in the -wal file. Every backup is integrity-checked after writing.

Restores are OFFLINE operations, and this is enforced: restore_database() takes sole, exclusive
access through SQLite itself and refuses (DatabaseInUse, nothing changed) while the API server,
scheduler or anything else has the database open. It then copies the backup INTO the live file
with the backup API - one transaction - instead of replacing the file, and never deletes -wal or
-shm by hand. The current security state and history are kept, not rolled back: Amazon
rate-limit state, login lockouts, user accounts (activation, roles, password hashes) and the
audit history behind the 24-hour price-change limit (see docs/DEPLOYMENT.md).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

log = logging.getLogger("fba.backup")


class BackupError(RuntimeError):
    pass


def sqlite_path(database_url: str) -> Path | None:
    """File path of a sqlite:/// URL, or None for other databases / in-memory."""
    if not database_url.startswith("sqlite:///") or ":memory:" in database_url:
        return None
    return Path(database_url[len("sqlite:///"):])


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)


def inspect(path: Path) -> dict:
    """Integrity, data mode, schema version and row counts of a database file (read-only)."""
    con = _ro(path)
    try:
        integrity = con.execute("pragma integrity_check").fetchone()[0]
        meta = dict(con.execute("select key, value from app_meta").fetchall())
        tables = [t for (t,) in con.execute(
            "select name from sqlite_master where type='table' and name not like 'sqlite_%'")]
        counts = {t: con.execute(f'select count(*) from "{t}"').fetchone()[0] for t in tables}
    finally:
        con.close()
    return {"integrity": integrity, "data_mode": meta.get("data_mode"),
            "schema_version": meta.get("schema_version"), "counts": counts}


def backup_database(db_path: Path, dest_dir: Path, label: str = "manual",
                    keep: int | None = None) -> Path:
    """Write a verified, self-contained copy of db_path into dest_dir. Never overwrites."""
    if not db_path.exists():
        raise BackupError(f"Database file not found: {db_path}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    target = dest_dir / f"{db_path.stem}-{label}-{stamp}.db"
    if target.exists():
        raise BackupError(f"Refusing to overwrite existing backup {target}")
    src = _ro(db_path)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
        dst.execute("pragma journal_mode=DELETE")  # single file, no -wal/-shm needed
    finally:
        dst.close()
        src.close()
    info = inspect(target)
    if info["integrity"] != "ok":
        target.unlink(missing_ok=True)
        raise BackupError(f"Backup failed its integrity check: {info['integrity']}")
    log.info("backup written: %s (%d tables)", target.name, len(info["counts"]))
    if keep:
        prune(dest_dir, db_path.stem, label, keep)
    return target


def prune(dest_dir: Path, stem: str, label: str, keep: int) -> list[Path]:
    """Keep only the newest `keep` backups with this label (other labels are untouched)."""
    files = sorted(dest_dir.glob(f"{stem}-{label}-*.db"), key=lambda p: p.name, reverse=True)
    removed = files[keep:]
    for f in removed:
        f.unlink()
    return removed


class DatabaseInUse(BackupError):
    """Another connection - API server, scheduler, CLI or any other program - has the database
    open, or another restore is running. Nothing was changed."""


@dataclass
class RestoreResult:
    safety_backup: Path | None      # the replaced database, saved first (None if there was none)
    sessions_revoked: int
    rate_limits_carried: int
    throttles_carried: int
    audit_id: int
    users_preserved: int = 0        # current accounts kept (activation, role, password hash)
    backup_only_users: list[str] = field(default_factory=list)  # in the backup, not current
    audit_rows_preserved: int = 0   # current audit history kept (incl. price-limit history)
    price_changes_24h: int = 0      # applied price changes of the last 24 h among them
    id_high_water: dict = field(default_factory=dict)  # per table: ids kept from reuse, marker


RESTORE_BUSY_TIMEOUT_SECONDS = 2.0
COPY_PAGES_PER_STEP = 256  # backup-API step size; the whole copy is still ONE transaction
_copy_progress = None      # test hook: called between copy steps (interruption tests)
PRICE_LIMIT_WINDOW_HOURS = 24  # services/pricing.py DAILY_WINDOW


def _sqlite_time(dt: datetime) -> str:
    """The format SQLAlchemy uses for this schema's datetimes: naive UTC."""
    return dt.astimezone(UTC).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")


def _locked(e: Exception) -> bool:
    text = str(e).lower()
    return "locked" in text or "busy" in text


def _check_meta(info: dict, expected_mode: str) -> int:
    """Data mode and schema version of an inspected database; returns the version."""
    from app.db import LATEST_SCHEMA_VERSION  # local import: app.db imports this module lazily

    if info["integrity"] != "ok":
        raise BackupError(f"Backup failed its integrity check: {info['integrity']}")
    if info["data_mode"] != expected_mode:
        raise BackupError(f"Backup is a '{info['data_mode']}' database; this installation is "
                          f"'{expected_mode}'. Refusing to restore.")
    raw = info["schema_version"] or "1"  # no stamp: from before versioning = baseline v1
    try:
        version = int(raw)
    except ValueError:
        raise BackupError(f"Backup has an invalid schema version {raw!r}") from None
    if not 1 <= version <= LATEST_SCHEMA_VERSION:
        raise BackupError(f"Backup schema version {version} is not supported by this release "
                          f"(1-{LATEST_SCHEMA_VERSION}). Refusing to restore.")
    return version


def _inspect_backup(path: Path) -> dict:
    try:
        return inspect(path)
    except sqlite3.OperationalError as e:
        if _locked(e):
            raise BackupError(f"The backup file is locked by another program ({e}); nothing "
                              "was changed") from None
        raise BackupError(f"{path} is a SQLite database but not an FBA Manager database or "
                          f"backup ({e}); nothing was changed") from None
    except sqlite3.DatabaseError as e:
        raise BackupError(f"Not a readable SQLite database: {path} ({e})") from None


def _validate_backup(backup_path: Path, db_path: Path, expected_mode: str) -> int:
    if not backup_path.is_file():
        raise BackupError(f"Backup file not found: {backup_path}")
    if db_path.exists() and (backup_path.resolve() == db_path.resolve()
                             or backup_path.samefile(db_path)):
        raise BackupError("The backup is the live database file itself. Refusing to restore.")
    return _check_meta(_inspect_backup(backup_path), expected_mode)


def _claim_exclusive(db_path: Path) -> sqlite3.Connection:
    """Open the live database and take SOLE, exclusive access - or raise DatabaseInUse.

    Leaving WAL mode is only possible while no other connection (any process) has the database
    open; SQLite then checkpoints every committed transaction from -wal into the main file and
    removes -wal/-shm itself. EXCLUSIVE locking mode keeps the lock after the first write, so
    nobody else can read or write until this connection closes."""
    x = sqlite3.connect(db_path, timeout=RESTORE_BUSY_TIMEOUT_SECONDS, isolation_level=None)
    try:
        mode = x.execute("pragma journal_mode").fetchone()[0].lower()
        if mode != "delete":
            got = x.execute("pragma journal_mode=DELETE").fetchone()[0].lower()
            if got != "delete":
                raise sqlite3.OperationalError(f"journal mode stayed {got!r}")
        x.execute("pragma locking_mode=EXCLUSIVE")
        x.execute("begin exclusive")
        x.execute("commit")                # the exclusive lock is now kept until close
        return x
    except sqlite3.OperationalError as e:
        x.close()
        raise DatabaseInUse(
            f"The database is in use ({e}): the API server, scheduler, another CLI command, "
            "a database browser or another restore has it open. Stop them and try again. "
            "Nothing was changed.") from None


def _release(x: sqlite3.Connection) -> None:
    try:
        x.execute("pragma journal_mode=WAL")   # what the app uses (it would set it anyway)
    except sqlite3.Error:
        pass
    x.close()


def _remove(path: Path) -> str | None:
    """Delete a file this restore created itself. Returns an error text instead of raising."""
    try:
        path.unlink(missing_ok=True)
        return None
    except OSError as e:
        return f"{type(e).__name__}: {e}"


def _tables(con: sqlite3.Connection) -> set[str]:
    return {n for (n,) in con.execute("select name from sqlite_master where type = 'table'")}


def _carry_rows(live: sqlite3.Connection, staging: sqlite3.Connection, table: str) -> int:
    """Replace `table` in staging with the live rows (creating it from the live DDL if the
    backup predates it). Raises on any failure: the caller aborts the restore."""
    if table not in _tables(live):
        return 0                                # the live database never had this state
    if table not in _tables(staging):
        ddl = live.execute("select sql from sqlite_master where type = 'table' and name = ?",
                           (table,)).fetchone()[0]
        staging.execute(ddl)
    cols = [r[1] for r in live.execute(f'pragma table_info("{table}")')]
    have = {r[1] for r in staging.execute(f'pragma table_info("{table}")')}
    if set(cols) - have:
        raise BackupError(f"Cannot keep the current {table}: the backup's table lacks "
                          f"{sorted(set(cols) - have)}. Restoring it would weaken current "
                          "protections, so nothing was restored")
    rows = live.execute(f'select {", ".join(cols)} from "{table}"').fetchall()
    staging.execute(f'delete from "{table}"')
    staging.executemany(f'insert into "{table}" ({", ".join(cols)}) values '
                        f'({", ".join("?" * len(cols))})', rows)
    return len(rows)


def _live_stop_readable(live: sqlite3.Connection) -> bool:
    """Same validity rule as app/emergency_stop.read_state: one row, flag exactly 0 or 1."""
    try:
        row = live.execute("select active, changed_at from emergency_stop where id = 1"
                           ).fetchone()
    except sqlite3.Error:
        return False
    return (row is not None and type(row[0]) is int and row[0] in (0, 1)
            and row[1] is not None)


def _carry_stop(live: sqlite3.Connection, staging: sqlite3.Connection, actor: str,
                now: datetime) -> int:
    """Keep the CURRENT emergency-stop state. If it cannot be read (table or row missing,
    invalid), the restored database gets the stop ACTIVE - never the backup's state, which may
    be "off". Returns the number of rows carried / written."""
    if _live_stop_readable(live):
        return _carry_rows(live, staging, "emergency_stop")
    if "emergency_stop" not in _tables(staging):
        from sqlalchemy.dialects import sqlite as sqlite_dialect
        from sqlalchemy.schema import CreateTable

        from app.models import EmergencyStop
        staging.execute(str(CreateTable(EmergencyStop.__table__).compile(
            dialect=sqlite_dialect.dialect())))
    staging.execute("delete from emergency_stop")
    staging.execute("insert into emergency_stop (id, active, reason, changed_by, changed_at, "
                    "version) values (1, 1, ?, ?, ?, 1)",
                    ("restore: the current emergency-stop state could not be read, so the "
                     "restored database starts with the stop ACTIVE", actor[:64],
                     _sqlite_time(now)))
    log.warning("restore: current emergency-stop state unreadable; restored database has it "
                "ACTIVE")
    return 1


def _copy_into_staging(backup_path: Path, staging_path: Path) -> None:
    # Python's backup() retries a busy SOURCE forever. Take the backup file's read lock first,
    # bounded by the busy timeout, and copy while holding it: the copy can then never be busy.
    src = sqlite3.connect(f"file:{backup_path.as_posix()}?mode=ro", uri=True,
                          timeout=RESTORE_BUSY_TIMEOUT_SECONDS, isolation_level=None)
    st = sqlite3.connect(staging_path, isolation_level=None)
    try:
        try:
            src.execute("begin")
            src.execute("select count(*) from sqlite_master").fetchone()
        except sqlite3.OperationalError as e:
            raise BackupError(f"The backup file is locked by another program ({e})") from None
        src.backup(st)
        src.execute("commit")
        st.execute("pragma journal_mode=DELETE")
    finally:
        st.close()
        src.close()


def _prepare_staging(backup_path: Path, live: sqlite3.Connection | None, staging_path: Path,
                     db_name: str, actor: str, mode: str, now: datetime,
                     safety: Path | None) -> RestoreResult:
    """Build the database exactly as it will be after the restore, in a private staging file:
    the backup's business data with the CURRENT security state kept, in ONE transaction:

    * shared Amazon rate-limit state, login lockouts and the emergency stop - not rolled back;
    * user accounts (activation, role, password hash) - an older backup can neither reactivate
      an account, nor bring back an old password, nor restore an old role. Only if the current
      database has no accounts at all are the backup's kept;
    * the audit history - append-only, and the source of the 24-hour cumulative price-change
      limit, so the current history (a superset of the backup's) is kept;
    * the id sequence of job_runs and alerts, which kept audit rows refer to (restore markers);
    * stale job / scheduler locks cleared, every session revoked, one audit row written.
    Any table that cannot be reconciled aborts the restore (BackupError), nothing changed."""
    _copy_into_staging(backup_path, staging_path)
    st = sqlite3.connect(staging_path, isolation_level=None)
    try:
        st.execute("begin immediate")
        rate_limits = throttles = users = audit_rows = stop_rows = operation_rows = 0
        backup_users = ({u for (u,) in st.execute("select username from users")}
                        if "users" in _tables(st) else set())
        current_users: set[str] = set()
        if live is not None:
            # Amazon's real allowance and current lockouts must not roll back with the data.
            rate_limits = _carry_rows(live, st, "api_rate_limits")
            throttles = _carry_rows(live, st, "login_throttle")
            # An older backup must never lift (or switch on) the emergency stop; if the current
            # state cannot be read, the restored database starts with it ACTIVE (fail closed).
            stop_rows = _carry_stop(live, st, actor, now)
            # Price-change operations are safety state too: an older backup must not make an
            # uncertain change disappear (that would unblock its SKU). Kept like the audit log.
            operation_rows = _carry_rows(live, st, "price_operations")
            if "users" in _tables(live):
                current_users = {u for (u,) in live.execute("select username from users")}
            if current_users:
                users = _carry_rows(live, st, "users")
            audit_rows = _carry_rows(live, st, "audit_logs")
        backup_only = sorted(backup_users - current_users) if current_users else []
        # Sole access was proven: no process is running, so no lock or claim can be held.
        if "job_locks" in _tables(st):
            st.execute("delete from job_locks")
        revoked = 0
        if "user_sessions" in _tables(st):
            if "users" in _tables(st):  # sessions of accounts that no longer exist
                st.execute("delete from user_sessions where user_id not in "
                           "(select id from users)")
            revoked = st.execute("update user_sessions set revoked_at = ? where revoked_at is "
                                 "null", (_sqlite_time(now),)).rowcount
        since = _sqlite_time(now - timedelta(hours=PRICE_LIMIT_WINDOW_HOURS))
        price_24h = st.execute("select count(*) from audit_logs where action = 'price_change' "
                               "and outcome = 'applied' and ts >= ?", (since,)).fetchone()[0]
        high_water = (_keep_id_high_water(live, st, backup_path, db_name, mode, now)
                      if live is not None else {})
        details = {"backup": str(backup_path), "safety_backup": str(safety) if safety else None,
                   "sessions_revoked": revoked,
                   "preserved": {"rate_limits": rate_limits, "login_throttles": throttles,
                                 "emergency_stop": stop_rows,
                                 "price_operations": operation_rows,
                                 "users": users, "audit_rows": audit_rows,
                                 "price_changes_last_24h": price_24h},
                   "backup_only_users_not_restored": backup_only,
                   "id_high_water": high_water}
        audit_id = st.execute(
            "insert into audit_logs (ts, actor, action, entity_type, entity_id, mode, outcome, "
            "details) values (?, ?, 'db_restore', 'database', ?, ?, 'succeeded', ?)",
            (_sqlite_time(now), actor[:64], db_name[:64], mode, json.dumps(details))).lastrowid
        st.execute("commit")
        if st.execute("pragma integrity_check").fetchone()[0] != "ok":
            raise BackupError("The prepared restore failed its integrity check")
        return RestoreResult(safety, revoked, rate_limits, throttles, audit_id, users,
                             backup_only, audit_rows, price_24h, high_water)
    finally:
        st.close()


# Tables whose ids the kept audit history refers to: (table, query for the highest id the
# audit log references). They have no AUTOINCREMENT, so SQLite gives a new row max(id) + 1 - an
# older backup would hand out ids that kept audit rows already point at.
_AUDIT_REFERENCED = (
    ("job_runs", "select max(job_run_id) from audit_logs"),
    ("alerts", "select max(cast(entity_id as integer)) from audit_logs "
               "where entity_type = 'alert'"),
)


def _keep_id_high_water(live: sqlite3.Connection, st: sqlite3.Connection, backup_path: Path,
                        db_name: str, mode: str, now: datetime) -> dict:
    """Keep the current id sequence of job_runs and alerts: when the current database (or its
    audit log) has used ids beyond the backup's highest, insert ONE restore marker row just
    above them, so new rows continue after it. Audit references to runs/alerts newer than the
    backup then point at nothing instead of at an unrelated new row. The marker must stay:
    deleting it would let the ids be reused again."""
    out = {}
    live_tables, staged = _tables(live), _tables(st)
    for table, referenced in _AUDIT_REFERENCED:
        if table not in staged:
            continue
        used = (live.execute(f"select max(id) from {table}").fetchone()[0]
                if table in live_tables else None)
        current = max(used or 0, st.execute(referenced).fetchone()[0] or 0)
        backup = st.execute(f"select max(id) from {table}").fetchone()[0] or 0
        marker = current + 1 if current > backup else None
        if marker is not None:
            ts = _sqlite_time(now)
            note = (f"Restore marker: the database was restored from {backup_path.name}. Ids "
                    f"{backup + 1}-{current} were used before the restore and are not reused.")
            if table == "job_runs":
                st.execute("insert into job_runs (id, job_name, trigger, status, attempts, "
                           "started_at, finished_at, duration_ms, result, mode) values "
                           "(?, 'db_restore', 'restore', 'succeeded', 0, ?, ?, 0, ?, ?)",
                           (marker, ts, ts, json.dumps({"restore_marker": True, "note": note}),
                            mode))
            else:
                st.execute("insert into alerts (id, dedupe_key, category, severity, title, "
                           "message, entity_type, entity_id, status, created_at, last_seen_at, "
                           "resolved_at, data_source) values (?, ?, 'system', 'info', "
                           "'Database restored from a backup', ?, 'database', ?, 'resolved', "
                           "?, ?, ?, ?)",
                           (marker, f"db_restore:{marker}", note, db_name[:64], ts, ts, ts,
                            mode))
        out[table] = {"before_restore": current, "backup": backup, "marker_id": marker}
    return out


def _write_safety_backup(x: sqlite3.Connection, safety_dir: Path, stem: str) -> Path:
    """A verified copy of the live database, taken through the exclusive connection. On failure
    the incomplete file (created by this restore, unique name) is removed - or reported."""
    safety_dir.mkdir(parents=True, exist_ok=True)
    path = _unique(safety_dir, f"{stem}-pre-restore")
    try:
        dst = sqlite3.connect(path)
        try:
            x.backup(dst)
            dst.execute("pragma journal_mode=DELETE")
        finally:
            dst.close()
        result = inspect(path)["integrity"]
        if result != "ok":
            raise BackupError(f"it failed its integrity check ({result})")
        return path
    except BaseException as e:
        problem = _remove(path)
        left = ("the incomplete copy was removed" if problem is None else
                f"the incomplete copy {path} could NOT be removed ({problem}) - delete it; it "
                "is not a valid backup")
        raise BackupError(f"Could not save a safety copy of the current database ({e}); {left}. "
                          "Nothing was changed.") from None


def restore_database(backup_path: Path, db_path: Path, expected_mode: str, safety_dir: Path,
                     *, actor: str = "cli") -> RestoreResult:
    """Restore a verified backup INTO the live database, in place. OFFLINE: refused (and nothing
    is changed) while anything else has the database open.

    1. Validate the backup: integrity, data mode, supported schema version, not the live file,
       not locked, an FBA Manager database.
    2. Take sole, exclusive access (see _claim_exclusive) - or raise DatabaseInUse.
    3. Save the current database (safety backup, includes everything that was in -wal).
    4. Prepare the restored content in a staging file, keeping the current security state and
       history (see _prepare_staging), then re-validate the staged data mode / schema version.
    5. Copy the staging file into the live database with SQLite's backup API: ONE transaction,
       protected by the rollback journal, so an error or a crash leaves the previous content.
       The file is never replaced or renamed and -wal/-shm are never touched by hand.
    Every failure raises BackupError saying what is unchanged and where the safety copy is.
    """
    version = _validate_backup(backup_path, db_path, expected_mode)
    if not db_path.exists():
        return _restore_into_new(backup_path, db_path, expected_mode, version, actor)
    x = _claim_exclusive(db_path)
    safety = staging = None
    copied = False
    try:
        safety = _write_safety_backup(x, safety_dir, db_path.stem)
        staging = _unique(safety_dir, f"{db_path.stem}-staging")
        result = _prepare_staging(backup_path, x, staging, db_path.name, actor, expected_mode,
                                  datetime.now(UTC), safety)
        _revalidate(staging, expected_mode, version)
        st = _ro(staging)
        try:
            st.backup(x, pages=COPY_PAGES_PER_STEP, progress=_copy_progress)
            copied = True
        finally:
            st.close()
        check = x.execute("pragma integrity_check").fetchone()[0]
        if check != "ok":  # cannot happen after a successful copy of a checked file; be loud
            raise BackupError(f"the restored database failed its integrity check ({check})")
        log.info("restored %s from %s (safety backup %s)", db_path.name, backup_path.name,
                 safety.name)
        return result
    except BaseException as e:
        reason = ("interrupted" if isinstance(e, KeyboardInterrupt) else
                  str(e) if isinstance(e, BackupError) else f"{type(e).__name__}: {e}")
        if staging is not None and (problem := _remove(staging)):
            reason += f" (the staging file {staging} could not be removed: {problem})"
        if isinstance(e, BackupError) and safety is None and not copied:
            raise  # validation / safety-copy failures already say what happened
        if copied:
            recovery = (f"The restored data WAS written. To go back, stop the app and restore "
                        f"the previous database from {safety}.")
        else:
            recovery = ("The live database was NOT changed (it is exactly as before). "
                        f"A verified copy of it is also at {safety}.")
        log.error("restore of %s failed: %s. %s", db_path.name, reason, recovery)
        raise BackupError(f"Restore failed: {reason}. {recovery}") from None
    finally:
        _release(x)
        if staging is not None:
            _remove(staging)


def _revalidate(staging: Path, expected_mode: str, version: int) -> None:
    """The backup file was read twice (validation, staging copy): it must not have changed into
    another data mode or schema version in between."""
    staged = _check_meta(inspect(staging), expected_mode)
    if staged != version:
        raise BackupError(f"the backup changed while it was being restored (schema version "
                          f"{version} at validation, {staged} when copied)")


def _restore_into_new(backup_path: Path, db_path: Path, expected_mode: str, version: int,
                      actor: str) -> RestoreResult:
    """No live database yet: build it completely in a staging file next to the target, then
    hard-link it into place. os.link never overwrites, so a database another process created
    meanwhile is left untouched, and a failure never leaves a partial or empty database."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    staging = _unique(db_path.parent, f"{db_path.stem}-staging")
    try:
        result = _prepare_staging(backup_path, None, staging, db_path.name, actor,
                                  expected_mode, datetime.now(UTC), None)
        _revalidate(staging, expected_mode, version)
        try:
            os.link(staging, db_path)
        except FileExistsError:
            raise BackupError(f"a database was created at {db_path} while restoring; it was "
                              "left untouched") from None
        log.info("restored new database %s from %s", db_path.name, backup_path.name)
        return result
    except BaseException as e:
        reason = ("interrupted" if isinstance(e, KeyboardInterrupt) else
                  str(e) if isinstance(e, BackupError) else f"{type(e).__name__}: {e}")
        raise BackupError(f"Restore failed: {reason}. No database was created at "
                          f"{db_path}.") from None
    finally:
        if (problem := _remove(staging)):
            log.warning("could not remove the staging file %s: %s", staging, problem)


def _unique(directory: Path, prefix: str) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    target = directory / f"{prefix}-{stamp}.db"
    if target.exists():
        raise BackupError(f"Refusing to overwrite {target}")
    return target
