@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\activate.bat" (
  echo Virtual environment missing. Running setup first...
  call setup.bat
  if errorlevel 1 exit /b 1
)

call ".venv\Scripts\activate.bat"
echo Starting local web app at http://127.0.0.1:5055
python app.py
endlocal
