@echo off
setlocal EnableExtensions
cd /d "%~dp0"

rem Запуск веб-интерфейса. Двойной клик из C:\Programms\fast_parser (или любой копии репо).
rem При первом запуске создаёт .venv и ставит пакет, если их ещё нет.

set "PY=.venv\Scripts\python.exe"
set "PORT=8765"

if not exist "%PY%" (
  echo Создаю виртуальное окружение .venv ...
  where py >nul 2>&1
  if %ERRORLEVEL% equ 0 (
    py -3.11 -m venv .venv 2>nul
    if not exist "%PY%" py -3 -m venv .venv
  ) else (
    python -m venv .venv
  )
  if not exist "%PY%" (
    echo Не найден Python 3.11+. Установите с https://www.python.org и отметьте Add to PATH.
    pause
    exit /b 1
  )
  echo Ставлю зависимости ...
  "%PY%" -m pip install -U pip
  "%PY%" -m pip install -e ".[dev]"
  if %ERRORLEVEL% neq 0 (
    echo Установка не удалась.
    pause
    exit /b 1
  )
) else (
  "%PY%" -c "import fast_parser" 1>nul 2>nul
  if %ERRORLEVEL% neq 0 (
    echo Пакет не установлен в .venv — ставлю ...
    "%PY%" -m pip install -U pip
    "%PY%" -m pip install -e ".[dev]"
    if %ERRORLEVEL% neq 0 (
      echo Установка не удалась.
      pause
      exit /b 1
    )
  )
)

for /f "delims=" %%p in ('"%PY%" -c "from fast_parser.config import load_settings; print(load_settings().web.port)"') do set "PORT=%%p"

rem Освободить порт, если прошлый сервер остался висеть.
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort %PORT% -State Listen -EA SilentlyContinue | ForEach-Object { Write-Host ('Stopping PID ' + $_.OwningProcess + ' on port ' + %PORT%); Stop-Process -Id $_.OwningProcess -Force -EA SilentlyContinue }"

set "URL=http://127.0.0.1:%PORT%"
echo.
echo fast_parser — веб: %URL%
echo Закройте окно или Ctrl+C, чтобы остановить сервер.
echo.
start "" "%URL%"

"%PY%" -m fast_parser web %*
set "EXITCODE=%ERRORLEVEL%"

if %EXITCODE% neq 0 (
  echo.
  echo Запуск завершился с кодом %EXITCODE%.
  pause
)
exit /b %EXITCODE%
