@echo off
REM === TranscriptionService – Windows Run Script ===
REM Usage: run.bat
REM
REM Windows runs under Waitress, not Gunicorn: Gunicorn is Unix-only and
REM fails on Windows with "No module named 'fcntl'". serve.py runs both
REM Waitress servers (user port + separate admin port) in one process,
REM which this app requires for its shared pipeline state.

setlocal enabledelayedexpansion
set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

REM The virtual environment must exist first
if not exist venv\Scripts\activate.bat (
    echo Virtual environment not found. Please run install.bat first.
    pause
    exit /b 1
)

REM Activate virtual environment
call venv\Scripts\activate.bat

if not exist requirements.txt (
    echo requirements.txt not found. Please run install.bat first.
    pause
    exit /b 1
)

REM Make sure dependencies are installed (safe to re-run)
pip install -r requirements.txt --quiet

REM Ports come from .env: TRANSCRIPTION_PORT (user interface, default 5123)
REM and ADMIN_PORT (admin panel, default 5124). serve.py reads them itself.
REM Firewall ADMIN_PORT off from end users; leave the user port open.

echo Starting TranscriptionService (user + admin ports from .env). Press Ctrl-C to stop.
python serve.py
pause
