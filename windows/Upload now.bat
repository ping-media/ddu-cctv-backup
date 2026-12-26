@echo off
setlocal
set PYTHONUTF8=1
cd /d "%~dp0.."
echo CCTV manual upload. Files already in S3 are skipped.
echo.
set "DAY="
set "CAMS="
set /p "DAY=Date, like 2026-12-24, or today (Enter = yesterday): "
set /p "CAMS=Cameras, like 2,3 (Enter = all in .env): "
if not defined DAY set "DAY=yesterday"
if defined CAMS (
  ".venv\Scripts\python.exe" backup.py --config .env --date "%DAY%" --cameras "%CAMS%"
) else (
  ".venv\Scripts\python.exe" backup.py --config .env --date "%DAY%"
)
echo.
if errorlevel 1 (echo FINISHED WITH PROBLEMS - see above.) else (echo FINISHED OK.)
pause
