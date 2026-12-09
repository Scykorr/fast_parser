@echo off
setlocal EnableExtensions
cd /d "%~dp0"

rem Double-click launcher for the web UI.
rem Does NOT open the browser — only `fast-parser web` does that, after /api/health=200.

set "PY=.venv\Scripts\python.exe"
set "PORT=8765"

if not exist "%PY%" (
  echo Creating .venv ...
  where py >nul 2>&1
  if %ERRORLEVEL% equ 0 (
    py -3.11 -m venv .venv 2>nul
    if not exist "%PY%" py -3 -m venv .venv
  ) else (
    python -m venv .venv
  )
  if not exist "%PY%" (
    echo Python 3.11+ not found. Install from https://www.python.org and enable Add to PATH.
    pause
    exit /b 1
  )
  echo Installing package ...
  "%PY%" -m pip install -U pip
  "%PY%" -m pip install -e ".[dev]"
  if %ERRORLEVEL% neq 0 (
    echo Install failed.
    pause
    exit /b 1
  )
) else (
  "%PY%" -c "import fast_parser" 1>nul 2>nul
  if %ERRORLEVEL% neq 0 (
    echo Package missing in .venv — installing ...
    "%PY%" -m pip install -U pip
    "%PY%" -m pip install -e ".[dev]"
    if %ERRORLEVEL% neq 0 (
      echo Install failed.
      pause
      exit /b 1
    )
  )
)

rem Port via -m module (no nested quotes that break cmd.exe).
for /f "delims=" %%p in ('"%PY%" -m fast_parser.print_web_port') do set "PORT=%%p"

echo.
echo fast_parser Web UI: http://127.0.0.1:%PORT%
echo Browser is opened once by Python after /api/health=200. This bat does not call start http.
echo Close this window or Ctrl+C to stop.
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
