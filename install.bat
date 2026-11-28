@echo off
REM === TranscriptionService – Windows Install Script ===
REM Usage: install.bat

setlocal enabledelayedexpansion
set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

echo === TranscriptionService Installation ===

REM 0. Check Python version: 3.11-3.13 supported (Pillow does not support 3.14+ yet)
python -c "import sys; sys.exit(0 if (3,11) <= sys.version_info[:2] <= (3,13) else 1)" 2>nul
if errorlevel 1 (
    echo Python 3.11 to 3.13 is required. Check your version with: python --version
    echo Python 3.14+ is not supported yet due to the Pillow dependency.
    pause
    exit /b 1
)

REM 1. Create virtual environment
echo [1/5] Creating virtual environment...
python -m venv venv

REM 2. Activate virtual environment
echo [2/5] Activating virtual environment...
call venv\Scripts\activate.bat

REM 3. Upgrade pip and install dependencies
echo [3/5] Installing Python dependencies...
pip install --upgrade pip --quiet
pip install -r requirements.txt --quiet

REM 4. Create .env if it doesn't exist
if not exist .env (
    echo [4/5] Creating .env from example...
    copy .env.example .env >nul
    echo Created .env. Please edit it with your settings before running.
) else (
    echo [4/5] .env already exists, skipping.
)

REM 5. Generate password hash (prompts for password)
echo Generating secure admin password hash...
python setup_admin.py

REM 6. Create transcriptions directory
if not exist transcriptions mkdir transcriptions

echo.
echo === Installation complete! ===
echo 1. Edit .env with your settings (especially ASSEMBLYAI_API_KEY and ADMIN_PASSWORD)
echo 2. Run: run.bat
echo.
pause
