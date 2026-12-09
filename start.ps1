$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

if (-not (Test-Path ".\.venv\Scripts\Activate.ps1")) {
  Write-Host "Virtual environment missing. Running setup first..."
  & ".\setup.ps1"
}

& ".\.venv\Scripts\Activate.ps1"
Write-Host "Starting local web app at http://127.0.0.1:5055"
python app.py
