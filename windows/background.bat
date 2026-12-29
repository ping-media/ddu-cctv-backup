@echo off
rem Started by Task Scheduler every 30 minutes, without a window. Results go to backup.log; the CCTV Backup window shows the progress
set PYTHONUTF8=1
cd /d "%~dp0.."
powershell -NoProfile -ExecutionPolicy Bypass -File windows\icon.ps1 >> backup.log 2>&1
".venv\Scripts\python.exe" backup.py --config .env --status status.json --queue queue --auto >> backup.log 2>&1
exit /b %ERRORLEVEL%
