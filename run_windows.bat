@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [1/3] Creating Python environment...
  py -3 -m venv .venv
  if errorlevel 1 goto error
)
echo [2/3] Installing dependencies...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto error
echo [3/3] Installing Playwright browser...
".venv\Scripts\python.exe" -m playwright install chromium
if errorlevel 1 goto error
".venv\Scripts\python.exe" src\main.py
if errorlevel 1 goto error
exit /b 0
:error
echo.
echo Startup failed. Keep this window open and send a screenshot of the error.
pause
exit /b 1
