"""Command line entry point (from backend/):  python -m app.cli <command>

  status                 show mode, config summary and recent job runs
  list-jobs              list registered jobs and their intervals
  seed-demo              populate the MOCK database (refuses in live mode)
  run-job NAME [--key K] run one job now (exit code 1 if it failed)
  run-due                run every job whose interval has elapsed (for cron / Task Scheduler)
  scheduler              run the interval scheduler in the foreground
"""

from __future__ import annotations

import argparse
import json
import sys

from sqlalchemy import select

from app.config import get_settings
from app.container import build_container
from app.jobs.scheduler import run_due, run_forever
from app.logging_setup import configure_logging
from app.models import JobRun


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _result(r) -> dict:
    return {"run_id": r.id, "job": r.job_name, "status": r.status, "attempts": r.attempts,
            "error": f"{r.error_type}: {r.error_message}" if r.error_type else r.error_message,
            "result": r.result}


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
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_logging(settings)
    c = build_container(settings)
    banner = f"[{settings.app_mode.value.upper()} MODE]"
    print(banner, file=sys.stderr)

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
    if args.cmd == "run-due":
        results = run_due(c.runner)
        _print([_result(r) for r in results])
        return 0 if all(r.ok or r.status == "skipped_locked" for r in results) else 1
    if args.cmd == "scheduler":
        run_forever(c.runner, args.tick)
    return 0


if __name__ == "__main__":
    sys.exit(main())
