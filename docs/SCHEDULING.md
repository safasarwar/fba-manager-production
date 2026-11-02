# Running scheduled jobs locally (Windows Task Scheduler)

> Nothing here is installed automatically. Register the task only after you've decided to. It
> runs in **mock mode** and never contacts Amazon.

## In the deployed container

The Docker image runs `python -m app.supervisor`. With `SCHEDULER_ENABLED=true` it starts this same scheduler loop next to the web server and restarts it if it exits; see [DEPLOYMENT.md](DEPLOYMENT.md). It's off by default, and a live-mode scheduler also needs `SCHEDULER_ALLOW_LIVE=true`. Don't register this Windows task for a database that a deployment already schedules: only one scheduler runs at a time anyway, but two setups make it unclear which one is active.

## How scheduling works

Each job has an interval in `backend/app/jobs/definitions.py`. For example, `sync_orders` runs every 30 minutes and `sync_catalog` every 6 hours. One **scheduler pass** (`python -m app.cli run-due`) runs every job whose interval has passed since its last `succeeded`, `failed` or `suspect` run, then exits.

It's safe to start a pass at any time, including twice at once:

* **Only one scheduler is active at a time.** The scheduler loop or a pass holds a scheduler lock in the database, separate from each job's own lock. A second loop or pass finds it held and exits with code **0** and the message "Another scheduler is already active; nothing was run." It records nothing in the run history.
* A job that's already running is skipped (`skipped_locked`), thanks to a database lock. This now happens only when someone uses **Run now** in the dashboard while the scheduler is running that job.
* Each pass gets an idempotency key per interval slot, so the same slot never runs twice (`skipped_duplicate`).
* A failing or suspect job waits a full interval before it's tried again; it isn't retried every few minutes. A run left behind by a killed process counts as failed too.

`backend/scripts/run_due.cmd` wraps one pass for Task Scheduler. It:

* switches to `backend\` and uses the project's own `.venv` Python,
* **forces `APP_MODE=mock`**, so switching to live mode has to be a deliberate edit,
* writes the last pass's output to `backend\logs\run_due_last.txt`, overwriting it each time. History is kept in the rotating `backend\logs\fba.log` and in the `job_runs` table, which the dashboard's Automation tab shows.
* exits with **0** if every due job succeeded or was skipped, or if another scheduler was already active. It exits **1** if any job failed or was suspect (Task Scheduler's "Last Run Result" shows `0x1`), and **130** if it was stopped.

Test it by hand first. From `backend\`:

```powershell
scripts\run_due.cmd; echo "exit code: $LASTEXITCODE"
Get-Content logs\run_due_last.txt
```

## Recommended task settings

| Setting | Value | Why |
|---|---|---|
| Trigger | Every **15 minutes**, indefinitely | Each job's own interval decides what actually runs |
| Run as | **Your user, "Run only when user is logged on"** | No stored password; the demo runs while you're logged in |
| Privileges | Normal (not "highest") | Nothing needs admin rights |
| If the task is already running | **Do not start a new instance** | Adds to the app's own lock |
| Stop the task if it runs longer than | **30 minutes** | Ends a hung pass. Task Scheduler kills the process outright, so its locks expire after `JOB_LOCK_TTL_SECONDS` (3 min) and the unfinished run is then marked failed (`AbandonedRun`) |
| Start the task as soon as possible after a missed start | On | Catches up after sleep or reboot |
| Power | Allow start on battery, don't stop on battery | Optional, for laptops |

Use **either** this task **or** `python -m app.cli scheduler` (the foreground loop), not both. If both run, whichever starts first is the active scheduler. The other exits straight away without running anything.

## Stopping the scheduler

Shutdown is cooperative. Python can't forcibly stop a job that's already running.

* **Ctrl+C or Ctrl+Break** in the scheduler's window (or **SIGTERM** on Linux and in Docker): no further job starts, and the running job is refused its next save. It ends with status **`interrupted`**:
  * work it saved before the stop (for example, completed order pages) is kept;
  * nothing after the stop is saved;
  * its lock and the scheduler lock are released, and the loop exits with code 0.
* A job that is waiting (on a rate limit, a network call, or a sleep in its own code) only notices when it next tries to save or finishes. Even if it keeps working, it can't save anything.
* **Press Ctrl+C or Ctrl+Break again** to interrupt it immediately. The run is still recorded as `interrupted` and the locks are released (exit code 130).
* `interrupted` runs raise no alert and don't count as an attempt: the job simply runs again when it's next due, and data freshness isn't shown as failed.
* **Closing the window, End task, Task Scheduler's time limit, a crash, or sleep/hibernation** stop the process without any cleanup. The unfinished run stays `running` until its lock expires (`JOB_LOCK_TTL_SECONDS`, 3 minutes). The next scheduler pass, the next run of that job or the next API start then marks it failed (`AbandonedRun`) with an alert.
* A process that wakes up after its lock was taken over can't save anything, and a scheduler that finds its ownership taken over exits with code 3.

## Hung jobs (watchdog)

Each job has a **maximum runtime** and a **stall limit** (`backend/app/jobs/definitions.py`). A job counts as making progress when an attempt starts, when it reaches a checkpoint (the live Amazon syncs check in before every page request) and whenever it saves.

| Jobs | Stall limit | Maximum runtime | Why |
|---|---|---|---|
| `sync_catalog`, `sync_orders`, `sync_inventory` | 18.5 min (worked out from the `SP_API_*` settings) | 1 hour | One page request may legitimately wait that long, counting rate-limit waits and the client's retries. A normal live run takes a few minutes. |
| `sync_pricing`, `check_account_health`, `sync_ppc` | 5 min | 15 min | No live integration yet, so the work is local only. To revisit with their integrations. |
| `cleanup_auth` | 5 min | 10 min | Bounded batches in the local database |
| `reconcile_price_changes` | 5 min | 15 min | First classifies price changes interrupted by a killed process, then reads back prices of uncertain ones (every 15 min). Only a fresh, unambiguous read-back counts. Never resends anything |
| `deliver_notifications` | 5 min | 15 min | Retries queued webhook notifications (every 15 min) |

When a run goes past either limit:

1. It's recorded straight away as **failed (`JobTimedOut`)**, with an alert, even if its thread never returns.
2. Its lock is no longer renewed, so it expires after `JOB_LOCK_TTL_SECONDS` (3 min) and the next run can start.
3. Everything the run tries afterwards is refused: further checkpoints, saves and retries. Data it saved earlier is kept, such as completed order pages and their resume point. A cancelled listings or inventory snapshot saves nothing.

Nothing forcibly stops the job's thread; Python can't do that. A request already in flight finishes or times out on its own: HTTP requests time out after `SP_API_TIMEOUT_SECONDS`, and SQLite gives up waiting after 15 s. The job then stops at its next checkpoint or save, without having saved anything. A job truly stuck forever in code that never returns would keep its thread until the process is restarted, but it can no longer save anything, and the job itself carries on with the next run.

## Registering the task (only when you decide to)

Run in PowerShell as your normal user. Check the path first.

```powershell
$cmd = "$HOME\Documents\AI_account_manager\backend\scripts\run_due.cmd"   # adjust if the project is elsewhere
$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$cmd`""
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
           -RepetitionInterval (New-TimeSpan -Minutes 15)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
           -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -StartWhenAvailable `
           -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "FBA Manager run-due (mock)" -TaskPath "\FBA Manager\" `
  -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
  -Description "Mock-mode scheduler pass for the FBA Manager demo. Never contacts Amazon."
```

Check, run once, pause, or remove it:

```powershell
Get-ScheduledTaskInfo -TaskPath "\FBA Manager\" -TaskName "FBA Manager run-due (mock)"
Start-ScheduledTask   -TaskPath "\FBA Manager\" -TaskName "FBA Manager run-due (mock)"
Disable-ScheduledTask -TaskPath "\FBA Manager\" -TaskName "FBA Manager run-due (mock)"
Unregister-ScheduledTask -TaskPath "\FBA Manager\" -TaskName "FBA Manager run-due (mock)" -Confirm:$false
```

## Before this could run in live mode (not now)

* Live integrations must exist and be tested (Phase 2). Today they refuse to run, so a live task would only produce failed runs and alerts.
* Change the wrapper's `APP_MODE` deliberately, in its own reviewed commit.
* A task that runs while nobody is logged on needs a dedicated low-privilege Windows account with a stored password. Decide that alongside deployment (Phase 7).
* Live account changes stay switched off unless all three live-mutation settings are set, and no scheduled job makes account changes today.

## Claude Code routines

Routines run in Anthropic's cloud. They can't reach this PC, `localhost` or the local SQLite file, so they're not a replacement for this task. Once the API is deployed with authentication, they'd suit review work such as a weekly PPC summary.
