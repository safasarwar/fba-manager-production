@echo off
rem One scheduler pass (python -m app.cli run-due), intended for Windows Task Scheduler.
rem See docs\SCHEDULING.md. Exit code 0 = all due jobs fine, 1 = a job failed or was suspect.
rem
rem APP_MODE is forced to mock here on purpose: switching a scheduled task to live mode must be
rem a deliberate, reviewed edit made together with the live-integration phase.
setlocal
set "APP_MODE=mock"
cd /d "%~dp0.."
if not exist logs mkdir logs
".venv\Scripts\python.exe" -m app.cli run-due > "logs\run_due_last.txt" 2>&1
set "RC=%ERRORLEVEL%"
endlocal & exit /b %RC%
