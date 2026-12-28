@echo off
setlocal
cd /d "%~dp0"

echo ============================================================
echo   Cricut Joy Xtra 600 DPI Trading Card Proxy Studio
echo ============================================================

REM Locate Python 3
where py >nul 2>&1
if %errorlevel%==0 (
    set "PYTHON_CMD=py -3"
) else (
    where python >nul 2>&1
    if %errorlevel%==0 (
        set "PYTHON_CMD=python"
    ) else (
        echo [ERROR] Python 3 was not found in PATH.
        echo Please install Python 3.10+ from https://www.python.org/downloads/
        echo and make sure "Add Python to PATH" is checked.
        pause
        exit /b 1
    )
)

REM Create virtual environment on first run
if not exist ".venv\Scripts\python.exe" (
    echo [1/2] Creating Python virtual environment in .venv ...
    %PYTHON_CMD% -m venv .venv
    if %errorlevel% neq 0 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
    echo [2/2] Installing required packages (one-time setup)...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\pip.exe" install -r requirements.txt
    if %errorlevel% neq 0 (
        echo [ERROR] Failed to install dependencies.
        pause
        exit /b 1
    )
)

echo Launching Cricut Joy Xtra 600 DPI Proxy Studio...
start "" ".venv\Scripts\pythonw.exe" main.py
endlocal
