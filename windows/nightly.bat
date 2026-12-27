@echo off
rem Started by Task Scheduler. Results go to backup.log; the CCTV Backup window shows the progress
set PYTHONUTF8=1
cd /d "%~dp0.."
".venv\Scripts\python.exe" backup.py --config .env --status status.json --queue queue --nightly >> backup.log 2>&1
exit /b %ERRORLEVEL%
