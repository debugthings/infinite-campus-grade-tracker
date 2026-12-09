$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

Write-Host ""
Write-Host "=== Infinite Campus Grade Tracker setup ==="
Write-Host ""

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
  Write-Host "Python was not found on PATH."
  Write-Host "Install Python 3.11+ from https://www.python.org/downloads/"
  Write-Host 'During setup, check "Add python.exe to PATH".'
  exit 1
}

if (-not (Test-Path ".venv")) {
  Write-Host "Creating virtual environment..."
  python -m venv .venv
}

& ".\.venv\Scripts\Activate.ps1"
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m playwright install chromium

if (-not (Test-Path "config.json")) {
  Copy-Item "config.example.json" "config.json"
  Write-Host "Created config.json from config.example.json"
}

Write-Host ""
Write-Host "Setup complete. Next: run .\start.ps1 or double-click start.bat"
Write-Host ""
