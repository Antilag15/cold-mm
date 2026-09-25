@echo off
rem ==========================================================================
rem  Cold MM - double-click to start the server.
rem  Same as running:  python start.py
rem  (first run creates .venv, installs requirements and copies .env.example
rem  to .env; then it starts the site - open the address it prints).
rem ==========================================================================
setlocal
cd /d "%~dp0"
title Cold MM

rem 1. The project's own virtual environment, once it exists.
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" start.py %*
    goto :end
)

rem 2. The Windows Python launcher (installed with python.org Python).
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 start.py %*
    goto :end
)

rem 3. python on PATH - but not the Microsoft Store placeholder, which only
rem    prints an install message.
where python >nul 2>nul
if %errorlevel%==0 (
    python -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>nul
    if not errorlevel 1 (
        python start.py %*
        goto :end
    )
)

echo.
echo  Python 3.12 or newer was not found.
echo  Install it from https://www.python.org/downloads/ - tick
echo  "Add python.exe to PATH" in the installer - then run this file again.
echo.
pause

:end
endlocal
