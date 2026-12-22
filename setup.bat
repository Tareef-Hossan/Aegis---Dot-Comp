@echo off
rem Aegis — one-shot setup. Creates .venv and installs all dependencies.
cd /d %~dp0
if not exist .venv (
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Could not create venv. Install Python 3.13+ from python.org first.
        pause
        exit /b 1
    )
)
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt
echo.
echo ============================================================
echo  Aegis is installed. To start it:
echo    .venv\Scripts\pythonw.exe aegis-daemon.py
echo  or for a visible console:
echo    .venv\Scripts\python.exe aegis.py
echo ============================================================
pause
