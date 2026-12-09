@echo off
setlocal
cd /d "%~dp0"

echo.
echo === Infinite Campus Grade Tracker setup ===
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found on PATH.
  echo Install Python 3.11+ from https://www.python.org/downloads/
  echo During setup, check "Add python.exe to PATH".
  pause
  exit /b 1
)

if not exist ".venv" (
  echo Creating virtual environment...
  python -m venv .venv
  if errorlevel 1 (
    echo Failed to create .venv
    pause
    exit /b 1
  )
)

call ".venv\Scripts\activate.bat"
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if errorlevel 1 (
  echo Failed to install Python packages.
  pause
  exit /b 1
)

echo Installing Playwright Chromium browser...
python -m playwright install chromium
if errorlevel 1 (
  echo Failed to install Playwright Chromium.
  pause
  exit /b 1
)

if not exist "config.json" (
  copy "config.example.json" "config.json" >nul
  echo Created config.json from config.example.json
)

echo.
echo Setup complete.
echo Next: double-click start.bat
echo.
pause
endlocal
