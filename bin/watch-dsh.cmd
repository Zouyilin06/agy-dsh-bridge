@echo off
setlocal

set "WATCH_SCRIPT=%~dp0..\src\agy_dsh_bridge\watch.py"
set "HARNESS_PYTHON=%LOCALAPPDATA%\Programs\DeepSeek Harness\resources\runtime\primary-runtime\dependencies\python\python.exe"

if exist "%HARNESS_PYTHON%" (
    "%HARNESS_PYTHON%" "%WATCH_SCRIPT%" %*
    exit /b %ERRORLEVEL%
)

where python >nul 2>nul
if not errorlevel 1 (
    python "%WATCH_SCRIPT%" %*
    exit /b %ERRORLEVEL%
)

where py >nul 2>nul
if not errorlevel 1 (
    py -3 "%WATCH_SCRIPT%" %*
    exit /b %ERRORLEVEL%
)

echo Python 3.10+ was not found. Install Python or the DeepSeek Harness runtime. 1>&2
exit /b 1
