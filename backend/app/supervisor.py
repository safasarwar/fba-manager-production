"""Process supervisor for the deployed container:  python -m app.supervisor

Runs the web server and, when SCHEDULER_ENABLED=true, the interval scheduler as two separate
child processes, so each keeps its own responsibility:
  * web       - uvicorn (dashboard + API; "Run now" only). Critical: if it exits, the supervisor
                stops everything and exits non-zero so the platform restarts the machine.
  * scheduler - `python -m app.cli scheduler` (the existing loop: singleton ownership, job locks,
                idempotency keys, retries, watchdog, cancellation, recovery). Started once the web
                server answers /api/health (its startup migrates and seeds first). If it exits for
                any reason - crash, ownership lost, another scheduler active - it is restarted
                after an exponential backoff; it never needs the web server to restart.
Only one scheduler can be active per database (the scheduler:singleton lock), so a second
supervisor, a cron pass or a manual `scheduler` started against the same database runs nothing.

Shutdown: the first SIGTERM / SIGINT (SIGBREAK on Windows) is forwarded to both children - the
scheduler stops cooperatively (the running job saves nothing more and ends `interrupted`),
uvicorn drains requests. A child still running after `grace_seconds` gets a second signal (the
scheduler then interrupts its job at once), and after `kill_after_seconds` more it is killed;
its locks then expire after JOB_LOCK_TTL_SECONDS and recovery takes over. A second signal to the
supervisor skips the grace period.

A live-mode scheduler also needs SCHEDULER_ALLOW_LIVE=true; otherwise only the web server runs.
The supervisor logs to the console only (the platform collects it), never secrets or settings.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field

log = logging.getLogger("fba.supervisor")

WEB_PORT = 8080
WEB_ARGV = [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0",
            "--port", str(WEB_PORT), "--workers", "1", "--no-server-header"]
SCHEDULER_ARGV = [sys.executable, "-m", "app.cli", "scheduler"]
SCHEDULER_LOG_FILE = "fba-scheduler.log"
EXIT_CRITICAL_CHILD = 1  # the web server exited on its own (its own non-zero code is kept)


@dataclass
class Backoff:
    initial: float = 5.0
    maximum: float = 300.0
    stable_after: float = 600.0  # a child that ran this long restarts with the initial delay

    def next(self, current: float | None, ran_for: float) -> float:
        if current is None or ran_for >= self.stable_after:
            return self.initial
        return min(self.maximum, current * 2)


@dataclass
class ProcessSpec:
    name: str
    argv: list[str]
    critical: bool = False
    env: dict[str, str] = field(default_factory=dict)  # added to the supervisor's environment
    ready: Callable[[], bool] | None = None  # start only once this returns True


@dataclass
class _Child:
    spec: ProcessSpec
    proc: subprocess.Popen | None = None
    started_at: float = 0.0
    delay: float | None = None
    restart_at: float | None = 0.0  # monotonic time to (re)start; None = waiting for nothing
    starts: int = 0


def _popen_kwargs() -> dict:
    # Windows: a new process group, so CTRL_BREAK_EVENT reaches only that child.
    return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}


def _signal(proc: subprocess.Popen) -> None:
    """The cooperative stop signal (SIGTERM; CTRL_BREAK_EVENT -> SIGBREAK on Windows)."""
    try:
        if os.name == "nt":
            os.kill(proc.pid, signal.CTRL_BREAK_EVENT)
        else:
            proc.send_signal(signal.SIGTERM)
    except (OSError, ProcessLookupError):
        pass  # already gone


class Supervisor:
    def __init__(self, specs: list[ProcessSpec], *, grace_seconds: float = 20.0,
                 kill_after_seconds: float = 10.0, backoff: Backoff | None = None,
                 poll_seconds: float = 0.5, cwd: str | None = None):
        self.children = [_Child(s) for s in specs]
        self.grace_seconds, self.kill_after_seconds = grace_seconds, kill_after_seconds
        self.backoff = backoff or Backoff()
        self.poll_seconds, self.cwd = poll_seconds, cwd
        self.stop_event = threading.Event()   # first stop request
        self.urgent = threading.Event()       # second stop request: skip the grace period

    def request_stop(self) -> None:
        if self.stop_event.is_set():
            self.urgent.set()
        self.stop_event.set()

    def child(self, name: str) -> _Child:
        return next(c for c in self.children if c.spec.name == name)

    def run(self) -> int:
        try:
            while not self.stop_event.is_set():
                code = self._tick()
                if code is not None:
                    return code
                self.stop_event.wait(self.poll_seconds)
            log.info("Stop requested: stopping %s",
                     ", ".join(c.spec.name for c in self.children if self._alive(c)) or "nothing")
            return 0
        finally:
            self._shutdown()

    # --- internals ------------------------------------------------------------------------

    @staticmethod
    def _alive(c: _Child) -> bool:
        return c.proc is not None and c.proc.poll() is None

    def _tick(self) -> int | None:
        now = time.monotonic()
        for c in self.children:
            if c.proc is not None:
                rc = c.proc.poll()
                if rc is None:
                    continue
                ran_for = now - c.started_at
                c.proc = None
                if c.spec.critical:
                    log.error("%s exited (code %s) after %.0f s; stopping the supervisor",
                              c.spec.name, rc, ran_for)
                    return rc or EXIT_CRITICAL_CHILD
                c.delay = self.backoff.next(c.delay, ran_for)
                c.restart_at = now + c.delay
                log.warning("%s exited (code %s) after %.0f s; restarting in %.0f s",
                            c.spec.name, rc, ran_for, c.delay)
            if c.proc is None and c.restart_at is not None and now >= c.restart_at:
                if c.spec.ready is not None and c.starts == 0 and not c.spec.ready():
                    continue  # first start waits for readiness; restarts do not
                self._start(c)
        return None

    def _start(self, c: _Child) -> None:
        env = {**os.environ, **c.spec.env}
        c.proc = subprocess.Popen(c.spec.argv, cwd=self.cwd, env=env, **_popen_kwargs())
        c.started_at, c.starts = time.monotonic(), c.starts + 1
        log.info("started %s (pid %s, start #%d)", c.spec.name, c.proc.pid, c.starts)

    def _shutdown(self) -> None:
        running = [c for c in self.children if self._alive(c)]
        for c in running:
            _signal(c.proc)
        for phase, timeout in (("second stop signal", self.grace_seconds),
                               ("kill", self.kill_after_seconds)):
            deadline = time.monotonic() + timeout
            while any(self._alive(c) for c in running) and time.monotonic() < deadline \
                    and not (phase == "second stop signal" and self.urgent.is_set()):
                time.sleep(0.1)
            late = [c for c in running if self._alive(c)]
            if not late:
                break
            for c in late:
                log.warning("%s still running: %s", c.spec.name, phase)
                if phase == "kill":
                    c.proc.kill()
                else:
                    _signal(c.proc)
        for c in running:
            if c.proc is not None:
                try:
                    rc = c.proc.wait(timeout=10)
                    log.info("%s stopped (code %s)", c.spec.name, rc)
                except subprocess.TimeoutExpired:
                    log.error("%s did not exit after being killed", c.spec.name)


def web_ready(port: int = WEB_PORT, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as r:
            return r.status == 200
    except OSError:
        return False


def build_specs(settings, ready: Callable[[], bool] = web_ready) -> list[ProcessSpec]:
    specs = [ProcessSpec("web", list(WEB_ARGV), critical=True)]
    if not settings.scheduler_enabled:
        log.info("Scheduler disabled (SCHEDULER_ENABLED is not true): running the web server only")
    elif not settings.is_mock and not settings.scheduler_allow_live:
        log.warning("Live mode: the scheduler is NOT started unless SCHEDULER_ALLOW_LIVE=true; "
                    "running the web server only")
    else:
        specs.append(ProcessSpec("scheduler", list(SCHEDULER_ARGV),
                                 env={"LOG_FILE": SCHEDULER_LOG_FILE}, ready=ready))
    return specs


def install_handlers(sup: Supervisor) -> None:
    def handler(signum, _frame):
        log.warning("%s received: stopping (send again to skip the grace period)",
                    signal.Signals(signum).name)
        sup.request_stop()

    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), handler)


def main() -> int:
    from app.config import get_settings
    from app.redaction import RedactingFormatter

    settings = get_settings()  # validates the configuration (mock lock etc.) before any start
    console = logging.StreamHandler()
    console.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    log.addHandler(console)
    log.setLevel(logging.INFO)
    log.propagate = False
    sup = Supervisor(build_specs(settings))
    install_handlers(sup)
    log.info("Supervisor started (mode=%s): %s", settings.app_mode.value,
             ", ".join(c.spec.name for c in sup.children))
    return sup.run()


if __name__ == "__main__":
    sys.exit(main())
