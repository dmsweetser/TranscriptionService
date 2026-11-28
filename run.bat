@echo off
REM === TranscriptionService – Windows Run Script ===
REM Usage: run.bat
REM
REM Windows runs under Waitress, not Gunicorn: Gunicorn is Unix-only and
REM fails on Windows with "No module named 'fcntl'". Waitress is a
REM single-process production server, which this app requires.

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

REM Port: TRANSCRIPTION_PORT from .env if set, else 5123
set "PORT=5123"
if exist .env (
    for /f "usebackq tokens=1,* delims==" %%A in (`findstr /b "TRANSCRIPTION_PORT=" .env`) do set "PORT=%%B"
)

echo Starting TranscriptionService on port %PORT% (Waitress). Press Ctrl-C to stop.
waitress-serve --listen=0.0.0.0:%PORT% --threads=16 app:app
pause
