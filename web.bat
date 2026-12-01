@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo Missing .venv — create it with: py -3.11 -m venv .venv
  pause
  exit /b 1
)

set "PY=.venv\Scripts\python.exe"
set "PORT=8765"

rem Read port from settings.yaml when possible.
for /f "delims=" %%p in ('.venv\Scripts\python.exe -c "from fast_parser.config import load_settings; print(load_settings().web.port)"') do set "PORT=%%p"

echo Web UI: http://127.0.0.1:%PORT%
echo Browser is opened once by fast-parser web AFTER /api/health=200. Do not start http:// here.
echo Look for console line: Otkrivayu brauzer: ... (1 raz) pid=...
echo If already running, the same instance is opened. Close this window or Ctrl+C to stop a new server.
echo.

"%PY%" -m fast_parser web %*
set "EXITCODE=%ERRORLEVEL%"

if %EXITCODE% neq 0 (
  echo.
  echo Web failed with exit code %EXITCODE%.
  echo Tip: fast-parser doctor
  pause
)
exit /b %EXITCODE%
