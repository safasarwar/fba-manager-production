"""Command line entry point (from backend/):  python -m app.cli <command>

  status                 show mode, config summary and recent job runs
  list-jobs              list registered jobs and their intervals
  seed-demo              populate the MOCK database (refuses in live mode)
  run-job NAME [--key K] run one job now (exit code 1 if it failed)
  run-due                run every job whose interval has elapsed (for cron / Task Scheduler)
  scheduler              run the interval scheduler in the foreground
                         Only one scheduler (loop or pass) is active at a time; another one
                         exits with code 0 without running anything. Ctrl+C / Ctrl+Break /
                         SIGTERM: stop safely (press again to interrupt the running job now).

User management (passwords are prompted for, never passed as arguments):
  create-user NAME --role viewer|operator|admin [--password-stdin]
  set-password NAME [--password-stdin]      also signs the user out everywhere
  set-role NAME ROLE                        also signs the user out everywhere
  deactivate NAME / activate NAME
  unlock NAME                               clear a login lockout
  list-users

Database (SQLite):
  db-info                show path, integrity, data mode, schema version and row counts
  backup-db [--dest DIR] write a verified backup (default BACKUP_DIR, keeps BACKUP_KEEP)
  restore-db FILE --yes  OFFLINE ONLY (stop the app first - it is refused while the API server,
                         scheduler or anything else has the database open): restore a verified
                         backup in place; all users must sign in again; current accounts,
                         audit history, rate limits and lockouts are kept; the
                         current database is backed up first

Safety:
  emergency-stop status                     show the application-wide emergency stop
  emergency-stop on|off --reason TEXT       switch it (audited; effective at once in every
                                            process; requests already sent are NOT recalled)
  price-change-resolve SKU --applied|--not-applied --reason TEXT
                         record the checked real outcome of an uncertain / mismatched price
                         change (after looking at Seller Central); nothing is sent
  price-operations [--unresolved]
                         list real price changes (state, prices, timestamps, next step);
                         read-only - e.g. to record them before any rollback
  recover-operations     classify price changes interrupted by a killed process (also done at
                         start-up and by reconcile_price_changes); never resends anything

SP-API (read-only; never run without the account owner's approval):
  sp-api-check [--operation listings|inventory] [--confirm]
                         without --confirm only prints the plan and sends nothing (exit 9)
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys

from sqlalchemy import select

from app.auth.passwords import PasswordPolicyError
from app.auth.service import ROLES, UserAdminError
from app.config import get_settings
from app.container import build_container
from app.jobs.scheduler import SchedulerOwnership, install_stop_handlers, run_due, run_forever
from app.logging_setup import configure_logging
from app.models import JobRun


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _result(r) -> dict:
    return {"run_id": r.id, "job": r.job_name, "status": r.status, "attempts": r.attempts,
            "error": f"{r.error_type}: {r.error_message}" if r.error_type else r.error_message,
            "result": r.result}


def _read_password(from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    first = getpass.getpass("New password: ")
    if first != getpass.getpass("Repeat password: "):
        raise UserAdminError("Passwords do not match")
    return first


def _db_command(settings, args) -> int:
    from pathlib import Path

    from app.backup import (
        BackupError,
        DatabaseInUse,
        backup_database,
        inspect,
        restore_database,
        sqlite_path,
    )

    db = sqlite_path(settings.resolved_database_url)
    if db is None:
        print("Only SQLite databases are supported by these commands.", file=sys.stderr)
        return 2
    try:
        if args.cmd == "db-info":
            if not db.exists():
                print(f"No database yet at {db}", file=sys.stderr)
                return 1
            _print({"path": str(db), **inspect(db)})
        elif args.cmd == "backup-db":
            dest = Path(args.dest) if args.dest else settings.resolved_backup_dir
            path = backup_database(db, dest, label="manual",
                                   keep=None if args.dest else settings.backup_keep)
            _print({"backup": str(path), **inspect(path)})
        else:
            if not args.yes:
                print("restore-db replaces the database. Stop the app first, then re-run with "
                      "--yes.", file=sys.stderr)
                return 2
            r = restore_database(Path(args.file), db, settings.data_source,
                                 settings.resolved_backup_dir, actor=f"cli:{getpass.getuser()}")
            try:
                info = inspect(db)
            except Exception as e:  # noqa: BLE001 - the restore itself succeeded
                info = {"inspect_error": f"{type(e).__name__}: {e}"}
            _print({"restored_from": args.file,
                    "previous_database_saved_to": str(r.safety_backup) if r.safety_backup
                    else None,
                    "sessions_revoked": r.sessions_revoked,
                    "kept_current": {"users": r.users_preserved,
                                     "audit_rows": r.audit_rows_preserved,
                                     "price_changes_last_24h": r.price_changes_24h,
                                     "rate_limits": r.rate_limits_carried,
                                     "login_throttles": r.throttles_carried},
                    "backup_only_users_not_restored": r.backup_only_users,
                    "audit_id": r.audit_id, **info})
            print("Restored. Everyone must sign in again. Start the app as usual: pending "
                  "schema migrations run at start, after a backup.", file=sys.stderr)
    except DatabaseInUse as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_DB_IN_USE
    except BackupError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        # Ctrl+C can land anywhere, even while restore_database is reporting an error, so it is
        # handled here. An unfinished copy is rolled back by SQLite (one transaction).
        if args.cmd != "restore-db":
            raise
        backups = sorted(settings.resolved_backup_dir.glob(f"{db.stem}-pre-restore-*.db"))
        where = (f"The most recent safety copy is {backups[-1]} - check its time stamp: if it "
                 "is older than this attempt, none was written for it." if backups else
                 "No safety copy was written.")
        print("Interrupted. An unfinished restore is rolled back by SQLite, so the database "
              f"should be exactly as before - check with `db-info`. {where}", file=sys.stderr)
        return EXIT_INTERRUPTED  # defined below with the scheduler commands
    return 0


EXIT_DB_IN_USE = 3  # restore-db: the database is open elsewhere; nothing was changed


USER_COMMANDS = {"create-user", "set-password", "set-role", "deactivate", "activate", "unlock",
                 "list-users"}


def _user_command(c, args) -> int:
    actor = f"cli:{getpass.getuser()}"
    auth = c.auth
    if args.cmd == "list-users":
        _print(auth.list_users())
    elif args.cmd == "create-user":
        auth.create_user(args.name, _read_password(args.password_stdin), args.role, actor=actor)
        print(f"Created user '{auth.normalise(args.name)}' with role {args.role}.")
    elif args.cmd == "set-password":
        auth.set_password(args.name, _read_password(args.password_stdin), actor=actor)
        print("Password changed; existing sessions signed out.")
    elif args.cmd == "set-role":
        auth.set_role(args.name, args.role, actor=actor)
        print(f"Role set to {args.role}; existing sessions signed out.")
    elif args.cmd in ("deactivate", "activate"):
        auth.set_active(args.name, args.cmd == "activate", actor=actor)
        print(f"User {args.cmd}d.")
    elif args.cmd == "unlock":
        auth.unlock(args.name, actor=actor)
        print("Login lockout cleared for that username.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("list-jobs")
    sub.add_parser("seed-demo")
    rj = sub.add_parser("run-job")
    rj.add_argument("name")
    rj.add_argument("--key", help="idempotency key; a run that already succeeded is skipped")
    sub.add_parser("run-due")
    sc = sub.add_parser("scheduler")
    sc.add_argument("--tick", type=int, default=60)
    cu = sub.add_parser("create-user")
    cu.add_argument("name")
    cu.add_argument("--role", required=True, choices=ROLES)
    cu.add_argument("--password-stdin", action="store_true")
    sp = sub.add_parser("set-password")
    sp.add_argument("name")
    sp.add_argument("--password-stdin", action="store_true")
    sr = sub.add_parser("set-role")
    sr.add_argument("name")
    sr.add_argument("role", choices=ROLES)
    for name in ("deactivate", "activate", "unlock"):
        sub.add_parser(name).add_argument("name")
    sub.add_parser("list-users")
    sub.add_parser("db-info")
    bk = sub.add_parser("backup-db")
    bk.add_argument("--dest", help="folder for the backup (default: BACKUP_DIR)")
    rs = sub.add_parser("restore-db")
    rs.add_argument("file")
    rs.add_argument("--yes", action="store_true", help="confirm the app is stopped")
    es = sub.add_parser("emergency-stop")
    es.add_argument("action", choices=["status", "on", "off"])
    es.add_argument("--reason", help="required for on / off (3-500 characters)")
    pr = sub.add_parser("price-change-resolve")
    pr.add_argument("sku")
    outcome = pr.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--applied", action="store_true",
                         help="the requested price IS live on the marketplace")
    outcome.add_argument("--not-applied", action="store_true",
                         help="the requested price is NOT live")
    pr.add_argument("--reason", required=True)
    sub.add_parser("recover-operations")
    po = sub.add_parser("price-operations")
    po.add_argument("--unresolved", action="store_true")
    ck = sub.add_parser("sp-api-check")
    ck.add_argument("--operation", choices=["listings", "inventory"], default="listings")
    ck.add_argument("--confirm", action="store_true",
                    help="actually contact Amazon (1 token exchange + 1 read request)")
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_logging(settings)
    if args.cmd in ("db-info", "backup-db", "restore-db"):  # never opens the app/migrations
        return _db_command(settings, args)
    if args.cmd == "sp-api-check":  # no database, jobs or mock data involved
        from app.sp_api_check import run_check
        return run_check(settings, check=args.operation, confirm=args.confirm)
    c = build_container(settings)
    banner = f"[{settings.app_mode.value.upper()} MODE]"
    print(banner, file=sys.stderr)

    if args.cmd in USER_COMMANDS:
        try:
            return _user_command(c, args)
        except (UserAdminError, PasswordPolicyError) as e:
            print(f"Error: {e}", file=sys.stderr)
            return 2

    if args.cmd in ("emergency-stop", "price-change-resolve", "recover-operations",
                    "price-operations"):
        return _safety_command(c, args)

    if args.cmd == "status":
        with c.session_factory() as s:
            runs = s.scalars(select(JobRun).order_by(JobRun.started_at.desc()).limit(10)).all()
        _print({"config": settings.public_summary(), "database": settings.resolved_database_url,
                "recent_runs": [{"id": r.id, "job": r.job_name, "status": r.status,
                                 "started_at": r.started_at, "error": r.error_message}
                                for r in runs]})
        return 0
    if args.cmd == "list-jobs":
        _print([{"name": j.name, "interval_minutes": j.interval_minutes,
                 "description": j.description} for j in c.runner.registry.values()])
        return 0
    if args.cmd == "seed-demo":
        if not settings.is_mock:
            print("Refusing to seed: APP_MODE is not 'mock'.", file=sys.stderr)
            return 2
        results = c.seed_mock_data()
        _print([_result(r) for r in results])
        return 0 if all(r.ok for r in results) else 1
    if args.cmd == "run-job":
        if args.name not in c.runner.registry:
            print(f"Unknown job '{args.name}'. Known: {', '.join(c.runner.registry)}",
                  file=sys.stderr)
            return 2
        r = c.runner.run(args.name, trigger="cli", idempotency_key=args.key)
        _print(_result(r))
        return 0 if r.ok else 1
    if args.cmd in ("run-due", "scheduler"):
        return _scheduler_command(c, args)
    return 0


def _safety_command(c, args) -> int:
    """Shell access to the server is the authorization here, as for the user commands."""
    from app import emergency_stop, outbox
    from app.services.pricing import recover_interrupted_operations, resolve_price_change

    actor = f"cli:{getpass.getuser()}"
    try:
        if args.cmd == "price-operations":
            from app.api.routes import operation_out
            from app.models import PriceOperation
            from app.operations import UNRESOLVED
            with c.session_factory() as s:
                q = select(PriceOperation).where(PriceOperation.mode == c.settings.data_source)
                if args.unresolved:
                    q = q.where(PriceOperation.state.in_(UNRESOLVED))
                _print([operation_out(op).model_dump(mode="json")
                        for op in s.scalars(q.order_by(PriceOperation.id))])
            return 0
        if args.cmd == "recover-operations":
            _print(recover_interrupted_operations(c.session_factory, c.settings,
                                                  notifier=c.notifier))
            return 0
        if args.cmd == "price-change-resolve":
            _print(resolve_price_change(c.session_factory, c.settings, sku=args.sku,
                                        applied=args.applied, reason=args.reason, actor=actor))
            return 0
        if args.action == "status":
            _print(emergency_stop.read_state(c.session_factory).to_dict())
            return 0
        state, outcome, audit_id = emergency_stop.set_stop(
            c.session_factory, c.settings, active=args.action == "on", reason=args.reason or "",
            actor=actor, via="cli")
        outbox.deliver_pending(c.session_factory, c.notifier)
        _print({**state.to_dict(), "outcome": outcome, "audit_id": audit_id})
        return 0
    except (ValueError, LookupError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2


EXIT_INTERRUPTED = 130  # conventional "terminated by Ctrl+C"


def _scheduler_command(c, args) -> int:
    install_stop_handlers(c.runner.stop_event)
    ownership = SchedulerOwnership(c.session_factory, c.settings)
    try:
        if args.cmd == "scheduler":
            outcome = run_forever(c.runner, ownership, args.tick)
            if outcome == "not_owner":
                print("Another scheduler is already active; nothing was run.", file=sys.stderr)
            return 3 if outcome == "lost" else 0
        if not ownership.acquire():
            print("Another scheduler is already active; nothing was run.", file=sys.stderr)
            _print([])
            return 0
        try:
            results = run_due(c.runner, ownership=ownership)
        finally:
            ownership.release()
        _print([_result(r) for r in results])
        if c.runner.stop_event.is_set():
            return EXIT_INTERRUPTED
        return 0 if all(r.ok or r.status in ("skipped_locked", "partial") for r in results) else 1
    except KeyboardInterrupt:
        print("Interrupted; the running job was recorded as interrupted and its lock released.",
              file=sys.stderr)
        return EXIT_INTERRUPTED
    finally:
        ownership.release()
        c.engine.dispose()  # closes connections cleanly (lets SQLite checkpoint its WAL)


if __name__ == "__main__":
    sys.exit(main())
