# Windows wrapper. Usage: .\scripts\setup.ps1 [--prod|--reset-demo|--status|--down]
Set-Location (Join-Path $PSScriptRoot "..")
python scripts/setup.py @args
