"""Milestone 8 step 1 remediation: review defects D1-D5, current security state and price-limit
history kept across a restore, OSError / interruption handling, cross-process restores, WAL-mode
backup sources and backups taken mid-job. Temporary databases only."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import backup as backup_module
from app import cli
from app.audit import record_audit
from app.auth.service import LoginFailed
from app.backup import BackupError, backup_database, inspect, restore_database
from app.container import build_container
from app.main import create_app
from app.services.alerts import upsert_alert
from app.services.pricing import PriceValidationError, change_price
from tests.conftest import TEST_PASSWORD, login, make_settings
from tests.test_restore import BACKEND, backups_of, db_file, dump, rows

NEW_PASSWORD = "a different mock-only passphrase 77"


@pytest.fixture
def live(seeded):
    seeded.auth.create_user("alice", TEST_PASSWORD, "admin", actor="t")
    seeded.auth.create_user("bob", TEST_PASSWORD, "viewer", actor="t")
    seeded.backup = backup_database(db_file(seeded), seeded.settings.resolved_backup_dir)
    return seeded


def restore(c, backup=None, **kw):
    return restore_database(backup or c.backup, db_file(c), c.settings.data_source,
                            c.settings.resolved_backup_dir, **kw)


# --- D1: locked vs not ours ---------------------------------------------------------------


def test_a_foreign_sqlite_file_is_not_reported_as_locked(live, tmp_path):
    foreign = tmp_path / "someone-elses.db"
    con = sqlite3.connect(foreign)
    con.execute("create table t (x)")
    con.commit()
    con.close()
    live.engine.dispose()
    with pytest.raises(BackupError) as exc:
        restore(live, foreign)
    assert "not an FBA Manager database" in str(exc.value)
    assert "locked" not in str(exc.value)


# --- D2 / D3: safety copy cleanup and reporting -------------------------------------------


@pytest.mark.parametrize("failure", ["corrupt", "disk_full"])
def test_an_incomplete_safety_copy_is_removed_and_nothing_changes(live, monkeypatch, failure):
    live.engine.dispose()
    before = dump(db_file(live))
    real_inspect = backup_module.inspect

    def inspect_safety(path):
        if "pre-restore" in Path(path).name:
            if failure == "disk_full":
                raise OSError(28, "No space left on device")
            return {**real_inspect(path), "integrity": "*** page 3: btree corrupt"}
        return real_inspect(path)

    monkeypatch.setattr(backup_module, "inspect", inspect_safety)
    with pytest.raises(BackupError) as exc:
        restore(live)
    msg = str(exc.value)
    assert "Could not save a safety copy" in msg and "incomplete copy was removed" in msg
    assert "Nothing was changed" in msg
    assert backups_of(live, "pre-restore") == [] and backups_of(live, "staging") == []
    assert dump(db_file(live)) == before


def test_a_safety_copy_that_cannot_be_removed_is_reported_with_its_path(live, monkeypatch):
    live.engine.dispose()
    real_inspect = backup_module.inspect
    monkeypatch.setattr(backup_module, "inspect", lambda p: {**real_inspect(p), "integrity": "bad"}
                        if "pre-restore" in Path(p).name else real_inspect(p))
    monkeypatch.setattr(backup_module, "_remove", lambda p: "PermissionError: in use")
    with pytest.raises(BackupError) as exc:
        restore(live)
    (left,) = backups_of(live, "pre-restore")
    assert str(left) in str(exc.value) and "could NOT be removed" in str(exc.value)
    assert "not a valid backup" in str(exc.value)


def test_failures_after_the_safety_copy_name_it_and_say_nothing_changed(live, monkeypatch,
                                                                       capsys):
    live.engine.dispose()
    before = dump(db_file(live))

    def disk_full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(backup_module, "_prepare_staging", disk_full)
    monkeypatch.setattr(cli, "get_settings", lambda: live.settings)
    assert cli.main(["restore-db", str(live.backup), "--yes"]) == 1
    out = capsys.readouterr()
    (safety,) = backups_of(live, "pre-restore")
    assert "No space left on device" in out.err and str(safety) in out.err
    assert "was NOT changed" in out.err
    assert '"restored_from"' not in out.out and "Restored." not in out.err   # no false success
    assert inspect(safety)["integrity"] == "ok" and dump(db_file(live)) == before
    assert backups_of(live, "staging") == []


def test_interrupting_the_copy_rolls_back_and_reports_it(live, monkeypatch):
    live.engine.dispose()
    before = dump(db_file(live))
    calls = []

    def ctrl_c(status, remaining, total):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(backup_module, "COPY_PAGES_PER_STEP", 5)
    monkeypatch.setattr(backup_module, "_copy_progress", ctrl_c)
    try:          # caught explicitly: an escaping KeyboardInterrupt would abort the test session
        restore(live)
        raised = None
    except BaseException as e:  # noqa: BLE001
        raised = e
    # restore_database converts the interrupt into a clear BackupError where it can. Python can
    # re-deliver a KeyboardInterrupt raised inside sqlite3's C callback while that error is
    # being built (observed on 3.14), so the CLI also handles it (next test). Either way the
    # safety properties must hold:
    assert isinstance(raised, (BackupError, KeyboardInterrupt)), repr(raised)
    if isinstance(raised, BackupError):
        assert "interrupted" in str(raised) and "NOT changed" in str(raised)
    assert dump(db_file(live)) == before                  # the copy was rolled back
    assert backups_of(live, "staging") == []              # cleaned up
    assert rows(db_file(live), "pragma integrity_check") == [("ok",)]   # and not left locked


def test_ctrl_c_during_a_cli_restore_gives_recovery_guidance_not_a_traceback(live, monkeypatch,
                                                                              capsys):
    live.engine.dispose()
    before = dump(db_file(live))
    calls = []

    def ctrl_c(status, remaining, total):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(backup_module, "COPY_PAGES_PER_STEP", 5)
    monkeypatch.setattr(backup_module, "_copy_progress", ctrl_c)
    monkeypatch.setattr(cli, "get_settings", lambda: live.settings)
    try:          # caught explicitly: an escaping KeyboardInterrupt would abort the test session
        code = cli.main(["restore-db", str(live.backup), "--yes"])
    except BaseException as e:  # noqa: BLE001
        code = e
    assert code in (1, cli.EXIT_INTERRUPTED), repr(code)
    err = capsys.readouterr().err
    assert "Traceback" not in err and "Restored." not in err
    (safety,) = backups_of(live, "pre-restore")
    assert str(safety) in err and ("Interrupted" in err or "interrupted" in err)
    assert dump(db_file(live)) == before


# --- D4: restoring into a missing database ------------------------------------------------


def test_a_failed_restore_into_a_missing_database_leaves_no_file(live, tmp_path, monkeypatch):
    target = tmp_path / "new" / "fba_mock.db"

    def disk_full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(backup_module, "_prepare_staging", disk_full)
    with pytest.raises(BackupError, match="No database was created"):
        restore_database(live.backup, target, "mock", tmp_path / "bk")
    assert not target.exists() and list(target.parent.iterdir()) == []


def test_a_database_created_meanwhile_by_another_process_is_never_overwritten(live, tmp_path,
                                                                              monkeypatch):
    target = tmp_path / "new" / "fba_mock.db"
    real = backup_module._revalidate

    def someone_creates_it(*a, **k):
        real(*a, **k)
        con = sqlite3.connect(target)        # e.g. the app starting at this very moment
        con.execute("create table theirs (x)")
        con.execute("insert into theirs values ('their data')")
        con.commit()
        con.close()

    monkeypatch.setattr(backup_module, "_revalidate", someone_creates_it)
    with pytest.raises(BackupError, match="left untouched"):
        restore_database(live.backup, target, "mock", tmp_path / "bk")
    assert rows(target, "select x from theirs") == [("their data",)]
    assert [p.name for p in target.parent.iterdir()] == ["fba_mock.db"]   # no staging left


def test_restoring_into_a_missing_database_creates_it_completely(live, tmp_path):
    target = tmp_path / "new" / "fba_mock.db"
    r = restore_database(live.backup, target, "mock", tmp_path / "bk")
    assert r.safety_backup is None and inspect(target)["integrity"] == "ok"
    assert [p.name for p in target.parent.iterdir()] == ["fba_mock.db"]


# --- D5: the backup changing between validation and copy -----------------------------------


@pytest.mark.parametrize("swap, match", [
    ("mode", "'live' database"),
    ("schema", "changed while it was being restored"),
])
def test_a_backup_swapped_after_validation_is_refused(live, monkeypatch, swap, match):
    live.engine.dispose()
    before = dump(db_file(live))
    real_claim = backup_module._claim_exclusive

    def claim_then_swap(path):
        x = real_claim(path)
        con = sqlite3.connect(live.backup)
        if swap == "mode":
            con.execute("update app_meta set value = 'live' where key = 'data_mode'")
        else:
            con.execute("update app_meta set value = '2' where key = 'schema_version'")
        con.commit()
        con.close()
        return x

    monkeypatch.setattr(backup_module, "_claim_exclusive", claim_then_swap)
    with pytest.raises(BackupError, match=match):
        restore(live)
    assert dump(db_file(live)) == before


# --- current security state is kept --------------------------------------------------------


def test_an_older_backup_cannot_reactivate_restore_old_passwords_or_elevate(live):
    auth = live.auth
    auth.set_active("bob", False, actor="t")             # after the backup: bob deactivated,
    auth.set_role("alice", "viewer", actor="t")          # alice demoted,
    auth.set_password("alice", NEW_PASSWORD, actor="t")  # and her password rotated,
    auth.create_user("carol", TEST_PASSWORD, "operator", actor="t")   # carol added
    live.engine.dispose()
    con = sqlite3.connect(live.backup)                   # dave exists only in the backup
    con.execute("insert into users (username, password_hash, role, is_active, created_at, "
                "password_changed_at) select 'dave', password_hash, 'admin', 1, created_at, "
                "password_changed_at from users where username = 'alice'")
    con.commit()
    con.close()
    r = restore(live)
    c2 = build_container(live.settings)
    users = {u["username"]: u for u in c2.auth.list_users()}
    assert users["bob"]["active"] is False                # not reactivated
    assert users["alice"]["role"] == "viewer"             # not re-elevated
    with pytest.raises(LoginFailed):
        c2.auth.login("alice", TEST_PASSWORD, ip="1.1.1.1", user_agent="t")   # old password
    c2.auth.login("alice", NEW_PASSWORD, ip="1.1.1.1", user_agent="t")       # current one
    assert "carol" in users and "dave" not in users       # current accounts only
    assert r.users_preserved == 3 and r.backup_only_users == ["dave"]
    with c2.session_factory() as s:
        details = s.execute(text("select details from audit_logs where id = :i"),
                            {"i": r.audit_id}).scalar()
    assert '"users": 3' in details and "dave" in details
    c2.engine.dispose()


def test_with_no_current_accounts_the_backups_accounts_are_kept(live):
    with live.engine.begin() as conn:
        conn.execute(text("delete from user_sessions"))
        conn.execute(text("delete from users"))
    live.engine.dispose()
    r = restore(live)
    assert r.users_preserved == 0 and r.backup_only_users == []
    assert {u for (u,) in rows(db_file(live), "select username from users")} == {"alice", "bob"}


def test_security_state_that_cannot_be_reconciled_aborts_the_restore(live):
    con = sqlite3.connect(live.backup)                   # the backup's users table lacks a column
    con.execute("alter table users drop column mfa_enrolled_at")
    con.commit()
    con.close()
    live.engine.dispose()
    before = dump(db_file(live))
    with pytest.raises(BackupError, match="Cannot keep the current users.*NOT changed"):
        restore(live)
    assert dump(db_file(live)) == before


# --- the 24-hour price-change limit is kept --------------------------------------------------


def test_restoring_an_older_backup_does_not_reset_the_daily_price_limit(live):
    sku = "MOCK-YOGA-M"                                    # 39.99, daily limit 20 %
    for price in (43.49, 46.99):                           # 16.8 % used after the backup
        change_price(live.session_factory, live.settings, live.clients.sp_api, sku=sku,
                     new_price=price, reason="test", actor="t", dry_run=False)
    live.engine.dispose()
    r = restore(live)
    assert r.price_changes_24h == 2 and r.audit_rows_preserved > 0
    c2 = build_container(live.settings)
    # The stored price is the backup's 39.99 again; an 8.75 % step is fine on its own, but the
    # 16.8 % already used in the last 24 h still counts.
    with pytest.raises(PriceValidationError, match="already moved 16.8%"):
        change_price(c2.session_factory, c2.settings, c2.clients.sp_api, sku=sku,
                     new_price=43.49, reason="test", actor="t", dry_run=False)
    c2.engine.dispose()


# --- backup sources and contents -------------------------------------------------------------


def test_a_wal_mode_backup_with_its_own_wal_file_is_restored_completely(live, tmp_path):
    src_dir = tmp_path / "walsrc"
    src_dir.mkdir()
    walsrc = src_dir / "copy.db"
    shutil.copyfile(live.backup, walsrc)
    subprocess.run([sys.executable, "-I", "-c", textwrap.dedent(f"""
        import os, sqlite3
        c = sqlite3.connect(r'{walsrc}')
        c.execute('pragma journal_mode=WAL')
        c.execute("insert into app_meta (key, value) values ('in_backup_wal', 'yes')")
        c.commit()
        os._exit(1)                                   # leaves committed rows only in -wal
    """)], check=False)
    assert Path(str(walsrc) + "-wal").exists()
    live.engine.dispose()
    restore(live, walsrc)
    assert rows(db_file(live), "select value from app_meta where key = 'in_backup_wal'") \
        == [("yes",)]


def test_a_backup_taken_mid_job_is_recovered_after_the_restore(live):
    con = sqlite3.connect(live.backup)
    con.execute("insert into job_runs (job_name, trigger, status, attempts, started_at, mode, "
                "lock_owner) values ('sync_orders', 'scheduler', 'running', 1, "
                "'2026-01-01 00:00:00.000000', 'mock', 'gone')")
    con.execute("insert into job_locks values ('sync_orders', 'gone', "
                "'2026-01-01 00:00:00.000000', '2099-01-01 00:00:00.000000')")
    con.commit()
    con.close()
    live.engine.dispose()
    restore(live)
    assert rows(db_file(live), "select count(*) from job_locks") == [(0,)]
    c2 = build_container(live.settings)
    assert len(c2.runner.recover_abandoned()) == 1        # closed as failed, not left running
    c2.engine.dispose()


# --- cross-process concurrent restores ----------------------------------------------------------

CHILD = textwrap.dedent("""
    import sys, time
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    from app.backup import DatabaseInUse, restore_database
    go = Path(sys.argv[2])
    print("ready", flush=True)
    while not go.exists():
        time.sleep(0.01)
    try:
        restore_database(Path(sys.argv[3]), Path(sys.argv[4]), "mock", Path(sys.argv[5]))
        sys.exit(0)
    except DatabaseInUse:
        sys.exit(3)
""")


def test_two_processes_restoring_at_once_never_interleave(live, tmp_path):
    live.engine.dispose()
    script, go = tmp_path / "child.py", tmp_path / "go"
    script.write_text(CHILD)
    args = [str(BACKEND), str(go), str(live.backup), str(db_file(live)),
            str(live.settings.resolved_backup_dir)]
    kids = [subprocess.Popen([sys.executable, str(script), *args], cwd=BACKEND,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in range(2)]
    for k in kids:                                        # both imported and waiting
        assert k.stdout.readline().strip() == "ready", k.stderr.read()
    go.write_text("go")
    codes = sorted(k.wait(180) for k in kids)
    for k in kids:
        k.stdout.close()
        k.stderr.close()
    assert codes in ([0, 3], [0, 0]), codes               # refused, or strictly one after other
    assert rows(db_file(live), "pragma integrity_check") == [("ok",)]
    assert rows(db_file(live), "select count(*) from audit_logs where action = 'db_restore'") \
        == [(codes.count(0),)]
    for safety in backups_of(live, "pre-restore"):
        assert inspect(safety)["integrity"] == "ok"


# --- ids that the kept audit history refers to are never reused -----------------------------

JOB_REFS = ("select a.id, j.job_name, j.trigger, j.started_at from audit_logs a left join "
            "job_runs j on j.id = a.job_run_id where a.job_run_id is not null")
ALERT_REFS = ("select a.id, al.title, al.created_at from audit_logs a left join alerts al on "
              "al.id = cast(a.entity_id as integer) where a.entity_type = 'alert'")


def max_id(path, table):
    return rows(path, f"select max(id) from {table}")[0][0]


def run_and_acknowledge_through_the_api(c):
    """What an operator does after the backup: two audited manual runs, one acknowledged alert."""
    with TestClient(create_app(c.settings, c)) as tc:
        login(tc, c, "admin")
        for _ in range(2):
            assert tc.post("/api/jobs/sync_inventory/run").status_code == 200
        with c.session_factory() as s:
            alert = upsert_alert(s, dedupe_key="test:after-backup", category="inventory",
                                 severity="warning", title="raised after the backup",
                                 message="m", data_source=c.settings.data_source)
            s.commit()
            alert_id = alert.id
        assert tc.post(f"/api/alerts/{alert_id}/acknowledge").status_code == 200
    c.engine.dispose()


def assert_healthy_and_writable(c2):
    con = sqlite3.connect(db_file(c2))
    try:
        con.execute("pragma foreign_keys=on")
        assert con.execute("pragma foreign_key_check").fetchall() == []
        assert con.execute("pragma integrity_check").fetchone()[0] == "ok"
    finally:
        con.close()
    probe = record_audit(c2.session_factory, actor="t", action="probe",
                         mode=c2.settings.data_source, outcome="succeeded")
    assert rows(db_file(c2), f"select action from audit_logs where id = {probe}") \
        == [("probe",)]


def test_audit_references_never_resolve_to_job_runs_or_alerts_created_after_a_restore(live):
    db = db_file(live)
    backup_runs, backup_alerts = max_id(db, "job_runs"), max_id(db, "alerts")
    run_and_acknowledge_through_the_api(live)
    used_runs, used_alerts = max_id(db, "job_runs"), max_id(db, "alerts")
    assert used_runs > backup_runs and used_alerts > backup_alerts
    jobs_before = {r[0]: r[1:] for r in rows(db, JOB_REFS)}
    alerts_before = {r[0]: r[1:] for r in rows(db, ALERT_REFS)}
    assert any(ref[1] == "api" for ref in jobs_before.values())   # the manual runs are referenced
    assert any(ref[0] == "raised after the backup" for ref in alerts_before.values())

    r = restore(live)
    assert r.id_high_water == {
        "job_runs": {"before_restore": used_runs, "backup": backup_runs,
                     "marker_id": used_runs + 1},
        "alerts": {"before_restore": used_alerts, "backup": backup_alerts,
                   "marker_id": used_alerts + 1}}
    ((details,),) = rows(db, f"select details from audit_logs where id = {r.audit_id}")
    assert json.loads(details)["id_high_water"] == r.id_high_water
    assert rows(db, f"select job_name, trigger, status, mode from job_runs where id = "
                f"{used_runs + 1}") == [("db_restore", "restore", "succeeded", "mock")]
    assert rows(db, f"select category, status, data_source from alerts where id = "
                f"{used_alerts + 1}") == [("system", "resolved", "mock")]

    c2 = build_container(live.settings)                  # the app starts again and moves on
    new_run = c2.runner.run("sync_inventory", trigger="scheduler")
    with c2.session_factory() as s:
        new_alert = upsert_alert(s, dedupe_key="test:after-restore", category="inventory",
                                 severity="warning", title="raised after the restore",
                                 message="m", data_source=c2.settings.data_source)
        s.commit()
        new_alert_id = new_alert.id
    assert new_run.id > used_runs + 1 and new_alert_id > used_alerts + 1
    c2.runner.run("cleanup_auth", trigger="scheduler")
    c2.runner.recover_abandoned()
    jobs_after = {r[0]: r[1:] for r in rows(db, JOB_REFS)}
    alerts_after = {r[0]: r[1:] for r in rows(db, ALERT_REFS)}
    for audit_id, ref in jobs_before.items():            # the same run, or none - never another
        assert jobs_after[audit_id] in (ref, (None, None, None)), audit_id
    for audit_id, ref in alerts_before.items():
        assert alerts_after[audit_id] in (ref, (None, None)), audit_id
    assert rows(db, f"select count(*) from job_runs where id = {used_runs + 1}") == [(1,)]
    assert rows(db, f"select count(*) from alerts where id = {used_alerts + 1}") == [(1,)]
    with TestClient(create_app(c2.settings, c2)) as tc:   # the dashboard lists the markers
        login(tc, c2, "admin")
        runs = tc.get("/api/jobs/runs", params={"job_name": "db_restore"})
        assert runs.status_code == 200 and [x["id"] for x in runs.json()] == [used_runs + 1]
        assert tc.get("/api/alerts", params={"status": "resolved"}).status_code == 200
        assert tc.get("/api/audit").status_code == 200
    assert_healthy_and_writable(c2)
    c2.engine.dispose()


def test_ids_referenced_only_by_the_audit_log_are_not_reused_either(live):
    db = db_file(live)
    run_and_acknowledge_through_the_api(live)
    used_runs, used_alerts = max_id(db, "job_runs"), max_id(db, "alerts")
    con = sqlite3.connect(db)                            # the referenced rows were deleted since
    con.execute(f"delete from job_runs where id = {used_runs}")
    con.execute(f"delete from alerts where id = {used_alerts}")
    con.commit()
    con.close()
    r = restore(live)
    assert r.id_high_water["job_runs"]["marker_id"] == used_runs + 1
    assert r.id_high_water["alerts"]["marker_id"] == used_alerts + 1


@pytest.mark.parametrize("current", ["equal", "lower"])
def test_no_marker_when_the_current_ids_do_not_exceed_the_backups(live, current):
    if current == "lower":                               # the backup is ahead of the database
        con = sqlite3.connect(live.backup)
        for i in range(3):
            con.execute("insert into job_runs (job_name, trigger, status, attempts, started_at, "
                        "mode) values ('sync_orders', 'scheduler', 'succeeded', 1, "
                        f"'2026-01-0{i + 1} 00:00:00.000000', 'mock')")
            con.execute("insert into alerts (dedupe_key, category, severity, title, message, "
                        "status, created_at, last_seen_at, data_source) values (?, 'inventory', "
                        "'info', 't', 'm', 'resolved', '2026-01-01 00:00:00.000000', "
                        "'2026-01-01 00:00:00.000000', 'mock')", (f"k{i}",))
        con.commit()
        con.close()
    db = db_file(live)
    backup_runs, backup_alerts = max_id(live.backup, "job_runs"), max_id(live.backup, "alerts")
    used_runs, used_alerts = max_id(db, "job_runs"), max_id(db, "alerts")
    assert (used_runs == backup_runs) == (used_alerts == backup_alerts) == (current == "equal")
    assert used_runs <= backup_runs and used_alerts <= backup_alerts
    live.engine.dispose()
    r = restore(live)
    assert r.id_high_water == {
        "job_runs": {"before_restore": used_runs, "backup": backup_runs, "marker_id": None},
        "alerts": {"before_restore": used_alerts, "backup": backup_alerts, "marker_id": None}}
    assert rows(db, "select count(*) from job_runs where job_name = 'db_restore'") == [(0,)]
    assert rows(db, "select count(*) from alerts where dedupe_key like 'db_restore:%'") == [(0,)]
    c2 = build_container(live.settings)
    assert c2.runner.run("sync_inventory", trigger="scheduler").id == backup_runs + 1
    assert_healthy_and_writable(c2)
    c2.engine.dispose()


def test_a_failed_marker_insert_leaves_the_live_database_unchanged(live):
    run_and_acknowledge_through_the_api(live)            # the current ids now exceed the backup's
    con = sqlite3.connect(live.backup)
    con.execute("create trigger refuse_markers before insert on job_runs "
                "when new.job_name = 'db_restore' begin select raise(abort, 'marker refused'); "
                "end")
    con.commit()
    con.close()
    before = dump(db_file(live))
    with pytest.raises(BackupError, match="marker refused.*NOT changed") as exc:
        restore(live)
    (safety,) = backups_of(live, "pre-restore")
    assert str(safety) in str(exc.value) and inspect(safety)["integrity"] == "ok"
    assert dump(db_file(live)) == before and backups_of(live, "staging") == []
    assert rows(db_file(live), "select count(*) from audit_logs where action = 'db_restore'") \
        == [(0,)]
