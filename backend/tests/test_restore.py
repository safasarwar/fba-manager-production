"""Milestone 8 step 1: safe, in-place database restoration.

Everything runs on temporary databases. "Unchanged" is checked with a full SQL dump of the live
database (iterdump), so nothing - schema, rows, sessions, rate limits - may differ.
"""

import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app import backup as backup_module
from app import cli
from app.backup import BackupError, DatabaseInUse, backup_database, inspect, restore_database
from app.container import build_container
from app.db import make_engine
from app.integrations.sp_api.http import OPERATIONS, SharedRateLimiter
from app.main import create_app
from app.models import AuditLog, JobLock, LoginThrottle, UserSession
from tests.conftest import TEST_PASSWORD, make_settings

BACKEND = Path(__file__).resolve().parents[1]
ORD = OPERATIONS["searchOrders"]


def db_file(c) -> Path:
    return Path(c.engine.url.database)


def dump(path: Path) -> list[str]:
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        return list(con.iterdump())
    finally:
        con.close()


def rows(path: Path, sql: str):
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


@pytest.fixture
def live(seeded):
    """A seeded live database with one active session, plus a backup taken from it."""
    seeded.auth.create_user("alice", TEST_PASSWORD, "viewer", actor="t")
    token, _ = seeded.auth.login("alice", TEST_PASSWORD, ip="1.1.1.1", user_agent="t")
    seeded.backup = backup_database(db_file(seeded), seeded.settings.resolved_backup_dir)
    seeded.token = token
    with seeded.engine.begin() as conn:      # the live database moves on after the backup
        conn.execute(text("insert into app_meta (key, value) values ('after_backup', 'x')"))
    return seeded


def restore(c, **kw):
    return restore_database(c.backup, db_file(c), c.settings.data_source,
                            c.settings.resolved_backup_dir, **kw)


def backups_of(c, label):
    return sorted(c.settings.resolved_backup_dir.glob(f"*-{label}-*.db"))


# --- refused while the database is in use -------------------------------------------------------


def test_refused_while_the_apps_connection_pool_holds_an_idle_connection(live):
    assert live.engine.pool.checkedin() >= 1             # the real QueuePool keeps it open
    before = dump(db_file(live))
    with pytest.raises(DatabaseInUse, match="in use.*Nothing was changed"):
        restore(live)
    live.engine.dispose()                                # what stopping the app does
    assert dump(db_file(live)) == before and backups_of(live, "pre-restore") == []
    assert restore(live).safety_backup is not None       # now it works


def test_refused_while_a_session_holds_a_write_transaction(live):
    with live.session_factory() as s:
        s.execute(text("insert into app_meta (key, value) values ('mid', 'tx')"))  # write lock
        with pytest.raises(DatabaseInUse):
            restore(live)
        s.rollback()
    live.engine.dispose()
    assert rows(db_file(live), "select value from app_meta where key = 'mid'") == []


def test_refused_while_the_api_server_runs(live):
    with TestClient(create_app(live.settings, live)) as tc:
        assert tc.get("/api/health").status_code == 200
        with pytest.raises(DatabaseInUse):
            restore(live)
    live.engine.dispose()                                # the server has stopped
    restore(live)


def test_refused_while_another_process_has_it_open_and_allowed_after_it_is_killed(live):
    live.engine.dispose()
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", textwrap.dedent(f"""
            import sqlite3, time
            c = sqlite3.connect(r'{db_file(live)}')
            c.execute('select count(*) from app_meta').fetchone()
            print('ready', flush=True)
            time.sleep(120)
        """)], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "ready"
        with pytest.raises(DatabaseInUse):
            restore(live)
    finally:
        child.kill()                                     # no clean close
        child.wait(30)
    restore(live)                                        # a killed process holds nothing


def test_concurrent_restores_exactly_one_wins(live):
    live.engine.dispose()
    barrier, outcomes = threading.Barrier(2), []

    def attempt():
        barrier.wait()
        try:
            restore(live)
            outcomes.append("restored")
        except DatabaseInUse:
            outcomes.append("in use")

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    # Serialised, never interleaved: the second is refused, or - if the first finished within
    # its busy timeout - runs afterwards as a complete restore of its own.
    assert len(outcomes) == 2 and "restored" in outcomes
    assert set(outcomes) <= {"restored", "in use"}
    assert rows(db_file(live), "pragma integrity_check") == [("ok",)]
    # The current audit history is kept, so a later restore keeps the earlier one's entry.
    assert rows(db_file(live), "select count(*) from audit_logs where action = 'db_restore'") \
        == [(outcomes.count("restored"),)]
    for safety in backups_of(live, "pre-restore"):
        assert inspect(safety)["integrity"] == "ok"


def test_a_process_starting_during_the_restore_waits_out_then_sees_the_restored_data(live,
                                                                                     monkeypatch):
    live.engine.dispose()
    seen = []

    def during_copy(status, remaining, total):
        if not seen:
            con = sqlite3.connect(db_file(live), timeout=0.2)
            try:
                con.execute("select count(*) from app_meta").fetchone()
                seen.append("got in")
            except sqlite3.OperationalError as e:
                seen.append(str(e))
            finally:
                con.close()

    monkeypatch.setattr(backup_module, "COPY_PAGES_PER_STEP", 5)
    monkeypatch.setattr(backup_module, "_copy_progress", during_copy)
    restore(live)
    assert seen == ["database is locked"]
    e = make_engine(live.settings.resolved_database_url)         # afterwards: normal access
    with e.connect() as conn:
        assert conn.execute(text("pragma journal_mode")).scalar() == "wal"
        assert conn.execute(text(
            "select count(*) from app_meta where key = 'after_backup'")).scalar() == 0
    e.dispose()


def test_no_one_can_write_between_the_safety_backup_and_the_copy(live, monkeypatch):
    """The window that matters: after the safety backup, while the restored content is being
    prepared. A write there would be in neither the safety copy nor the result - lost."""
    live.engine.dispose()
    attempts = []
    real = backup_module._prepare_staging

    def other_process_writes_meanwhile(*a, **k):
        con = sqlite3.connect(db_file(live), timeout=0.2)
        try:
            con.execute("insert into app_meta (key, value) values ('sneaked_in', 'x')")
            con.commit()
            attempts.append("written")
        except sqlite3.OperationalError as e:
            attempts.append(str(e))
        finally:
            con.close()
        return real(*a, **k)

    monkeypatch.setattr(backup_module, "_prepare_staging", other_process_writes_meanwhile)
    restore(live)
    assert attempts == ["database is locked"]


# --- WAL data, interruption, crash ---------------------------------------------------------


def test_committed_wal_data_of_a_crashed_process_is_saved_not_deleted(live):
    live.engine.dispose()
    subprocess.run([sys.executable, "-I", "-c", textwrap.dedent(f"""
        import os, sqlite3
        c = sqlite3.connect(r'{db_file(live)}')
        c.execute("insert into app_meta (key, value) values ('only_in_wal', 'committed')")
        c.commit()
        os._exit(1)                                   # crash: no checkpoint, -wal left behind
    """)], check=False)
    wal = Path(str(db_file(live)) + "-wal")
    assert wal.exists() and wal.stat().st_size > 0
    r = restore(live)
    assert rows(r.safety_backup, "select value from app_meta where key = 'only_in_wal'") \
        == [("committed",)]                               # nothing committed was lost


def test_an_error_during_the_copy_leaves_the_previous_database(live, monkeypatch):
    live.engine.dispose()
    before = dump(db_file(live))
    steps = []

    def fail_midway(status, remaining, total):
        steps.append(remaining)
        if len(steps) == 2:
            raise RuntimeError("simulated failure mid-copy")

    monkeypatch.setattr(backup_module, "COPY_PAGES_PER_STEP", 5)
    monkeypatch.setattr(backup_module, "_copy_progress", fail_midway)
    with pytest.raises(RuntimeError, match="mid-copy"):
        restore(live)
    assert dump(db_file(live)) == before                  # previous content, byte for byte
    assert rows(db_file(live), "pragma integrity_check") == [("ok",)]
    assert len(backups_of(live, "pre-restore")) == 1      # the safety copy stays
    assert backups_of(live, "staging") == []              # no leftovers


def test_a_process_killed_mid_copy_leaves_the_previous_database(live):
    live.engine.dispose()
    before = dump(db_file(live))
    s = live.settings
    r = subprocess.run([sys.executable, "-I", "-c", textwrap.dedent(f"""
        import os, sys
        from pathlib import Path
        sys.path.insert(0, r'{BACKEND}')
        from app import backup
        backup.COPY_PAGES_PER_STEP = 5
        calls = []
        def die(status, remaining, total):
            calls.append(1)
            if len(calls) == 3:
                os._exit(7)                           # killed in the middle of the copy
        backup._copy_progress = die
        backup.restore_database(Path(r'{live.backup}'), Path(r'{db_file(live)}'), 'mock',
                                Path(r'{s.resolved_backup_dir}'))
    """)], cwd=BACKEND, capture_output=True, text=True, timeout=180)
    assert r.returncode == 7, r.stderr
    e = make_engine(s.resolved_database_url)              # the next start of the app
    with e.connect() as conn:
        assert conn.execute(text("pragma integrity_check")).scalar() == "ok"
    e.dispose()
    assert dump(db_file(live)) == before                  # rolled back to the previous content


# --- validation before anything is changed ------------------------------------------------


def _variant(c, tmp_path, name, sql):
    p = tmp_path / name
    con = sqlite3.connect(c.backup)
    dst = sqlite3.connect(p)
    con.backup(dst)
    con.close()
    dst.executescript(sql)
    dst.commit()
    dst.close()
    return p


@pytest.mark.parametrize("kind, match", [
    ("newer_schema", "schema version 99 is not supported"),
    ("bad_schema", "invalid schema version"),
    ("wrong_mode", "'live' database"),
    ("corrupt", "Not a readable SQLite database"),
    ("missing", "not found"),
    ("live_file", "live database file itself"),
    ("hardlink_to_live", "live database file itself"),
])
def test_bad_backups_are_refused_before_the_live_database_is_touched(live, tmp_path, kind,
                                                                     match):
    live.engine.dispose()
    before = dump(db_file(live))
    backup = {
        "newer_schema": lambda: _variant(live, tmp_path, "n.db",
                                         "update app_meta set value='99' where key='schema_version'"),
        "bad_schema": lambda: _variant(live, tmp_path, "b.db",
                                       "update app_meta set value='x' where key='schema_version'"),
        "wrong_mode": lambda: _variant(live, tmp_path, "w.db",
                                       "update app_meta set value='live' where key='data_mode'"),
        "corrupt": lambda: (tmp_path / "c.db").write_bytes(b"not a database") and tmp_path / "c.db",
        "missing": lambda: tmp_path / "nope.db",
        "live_file": lambda: db_file(live),
        "hardlink_to_live": lambda: (os.link(db_file(live), tmp_path / "h.db"),
                                     tmp_path / "h.db")[1],
    }[kind]()
    with pytest.raises(BackupError, match=match):
        restore_database(backup, db_file(live), "mock", live.settings.resolved_backup_dir)
    assert dump(db_file(live)) == before
    assert backups_of(live, "pre-restore") == []


@pytest.mark.parametrize("when", ["before_validation", "after_validation"])
def test_a_locked_backup_file_fails_within_bounds_instead_of_hanging(live, tmp_path,
                                                                    monkeypatch, when):
    """Python's sqlite3 backup() retries a busy SOURCE forever. If another process locks the
    backup file - already, or only after it was validated - the restore must give up after its
    busy timeout with a clear error and the live database unchanged, instead of hanging while
    it holds the live database exclusively."""
    live.engine.dispose()
    before = dump(db_file(live))
    locked = tmp_path / "locked-backup.db"
    src = sqlite3.connect(live.backup)
    dst = sqlite3.connect(locked)
    src.backup(dst)
    src.close()
    dst.close()
    holder = sqlite3.connect(locked, timeout=0, check_same_thread=False)
    if when == "before_validation":
        holder.execute("begin exclusive")                 # e.g. another program writing it
    else:
        real_claim = backup_module._claim_exclusive

        def claim_then_someone_locks_the_backup(path):
            x = real_claim(path)
            holder.execute("begin exclusive")             # right after validation passed
            return x

        monkeypatch.setattr(backup_module, "_claim_exclusive",
                            claim_then_someone_locks_the_backup)
    outcome = []

    def run():
        try:
            restore_database(locked, db_file(live), "mock", live.settings.resolved_backup_dir)
            outcome.append("restored")
        except BackupError as e:
            outcome.append(str(e))

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(60)
    holder.rollback()
    holder.close()
    t.join(60)
    assert outcome and "locked" in outcome[0], outcome     # finished, with a clear error
    assert dump(db_file(live)) == before


# --- what a restore keeps, revokes and records -------------------------------------------------


def test_current_rate_limits_and_lockouts_are_carried_over_not_rolled_back(live):
    lim = SharedRateLimiter(live.session_factory, clock=lambda: 5000.0, sleep=lambda _s: None)
    for _ in range(20):                                   # the real allowance was used up
        lim.acquire(ORD, 600)
    lim.throttled(ORD, 900, 1.0)                          # and Amazon throttled us
    for _ in range(live.settings.login_max_failures):     # a current lockout
        try:
            live.auth.login("alice", "wrong password!!", ip="9.9.9.9", user_agent="t")
        except Exception:  # noqa: BLE001
            pass
    live.engine.dispose()
    current_limits = rows(db_file(live), "select * from api_rate_limits order by key")
    current_throttles = rows(db_file(live), "select * from login_throttle order by key")
    assert current_limits and any(r[3] is not None for r in current_throttles)
    r = restore(live)
    assert r.rate_limits_carried == len(current_limits) and r.throttles_carried >= 1
    assert rows(db_file(live), "select * from api_rate_limits order by key") == current_limits
    assert rows(db_file(live), "select * from login_throttle order by key") == current_throttles


def test_if_carrying_the_rate_limit_state_fails_nothing_is_restored(live, monkeypatch):
    live.engine.dispose()
    before = dump(db_file(live))
    real = backup_module._carry_rows

    def fail_on_rate_limits(live_con, staging, table):
        if table == "api_rate_limits":
            raise BackupError("simulated: cannot carry the rate-limit state")
        return real(live_con, staging, table)

    monkeypatch.setattr(backup_module, "_carry_rows", fail_on_rate_limits)
    with pytest.raises(BackupError, match="rate-limit state"):
        restore(live)
    assert dump(db_file(live)) == before and backups_of(live, "staging") == []


def test_sessions_are_revoked_stale_locks_cleared_and_an_audit_row_written(live):
    con = sqlite3.connect(live.backup)                    # a stale lock captured in the backup
    con.execute("insert into job_locks values ('scheduler:singleton', 'gone', "
                "'2026-01-01 00:00:00.000000', '2099-01-01 00:00:00.000000')")
    con.commit()
    con.close()
    live.engine.dispose()
    r = restore(live, actor="cli:tester")
    assert r.sessions_revoked >= 1
    c2 = build_container(live.settings)
    assert c2.auth.authenticate(live.token) is None       # must sign in again
    with c2.session_factory() as s:
        assert s.scalars(select(UserSession).where(UserSession.revoked_at.is_(None))).all() == []
        assert s.scalars(select(JobLock)).all() == []
        a = s.get(AuditLog, r.audit_id)
    assert (a.action, a.actor, a.outcome) == ("db_restore", "cli:tester", "succeeded")
    assert a.details["sessions_revoked"] == r.sessions_revoked
    assert a.details["safety_backup"] == str(r.safety_backup)
    c2.engine.dispose()


def test_restoring_into_a_missing_database_creates_it(live, tmp_path):
    target = tmp_path / "fresh" / "fba_mock.db"
    r = restore_database(live.backup, target, "mock", tmp_path / "bk")
    assert r.safety_backup is None and inspect(target)["integrity"] == "ok"


# --- legacy backups -----------------------------------------------------------------------------


@pytest.mark.parametrize("legacy", ["pre_versioning_v1", "v2"])
def test_legacy_backups_restore_and_then_migrate_keeping_the_carried_state(live, legacy):
    con = sqlite3.connect(live.backup)                    # turn the backup into an older one
    con.execute("drop table api_rate_limits")
    if legacy == "v2":
        con.execute("update app_meta set value = '2' where key = 'schema_version'")
    else:
        con.execute("alter table job_runs drop column lock_owner")
        con.execute("delete from app_meta where key = 'schema_version'")
    con.commit()
    con.close()
    lim = SharedRateLimiter(live.session_factory, clock=lambda: 5000.0, sleep=lambda _s: None)
    lim.acquire(ORD, 600)
    live.engine.dispose()
    current_limits = rows(db_file(live), "select * from api_rate_limits")
    restore(live)
    c2 = build_container(live.settings)                   # the next start migrates it
    with c2.engine.connect() as conn:
        assert conn.execute(text(
            "select value from app_meta where key = 'schema_version'")).scalar() == "3"
    c2.engine.dispose()
    assert rows(db_file(live), "select * from api_rate_limits") == current_limits


# --- CLI ---------------------------------------------------------------------------------------


def test_cli_reports_in_use_clearly_and_succeeds_once_stopped(live, monkeypatch, capsys):
    monkeypatch.setattr(cli, "get_settings", lambda: live.settings)
    assert cli.main(["restore-db", str(live.backup), "--yes"]) == cli.EXIT_DB_IN_USE
    err = capsys.readouterr().err
    assert "in use" in err and "Nothing was changed" in err and "Traceback" not in err
    live.engine.dispose()
    assert cli.main(["restore-db", str(live.backup), "--yes"]) == 0
    out = capsys.readouterr()
    assert '"sessions_revoked"' in out.out and "sign in again" in out.err


def test_cli_refuses_a_newer_schema_backup_with_a_clear_message(live, tmp_path, monkeypatch,
                                                               capsys):
    monkeypatch.setattr(cli, "get_settings", lambda: live.settings)
    newer = _variant(live, tmp_path, "n.db",
                     "update app_meta set value='99' where key='schema_version'")
    live.engine.dispose()
    assert cli.main(["restore-db", str(newer), "--yes"]) == 1
    assert "not supported by this release" in capsys.readouterr().err
