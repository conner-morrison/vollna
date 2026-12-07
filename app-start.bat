@echo off
rem Double-click to start the Vollna scraper control panel (http://127.0.0.1:8787 by default).
rem Keep this window open while you use it; close it (or press Ctrl+C) to stop the server.
rem If the server already runs, this only opens it. If another program holds the port, the server
rem starts on the next free one instead.
setlocal
title Vollna scraper
cd /d "%~dp0"

set "PORT_NO=8787"
if defined PORT set "PORT_NO=%PORT%"

rem Find Python: the usual install first, then the py launcher.
set "PY="
set "PY_ARGS="
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PY (
    for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%D\python.exe" set "PY=%%D\python.exe"
)
if not defined PY (
    where py >nul 2>nul && set "PY=py" && set "PY_ARGS=-3"
)
if not defined PY (
    echo Python was not found. Install Python 3 from https://www.python.org/downloads/
    pause
    exit /b 1
)

rem Which port: the running Vollna server's, or the first free one from PORT_NO on.
set "STATE="
set "FOUND="
for /f "tokens=1,2" %%A in ('call "%PY%" %PY_ARGS% app_port.py %PORT_NO%') do (
    set "STATE=%%A"
    set "FOUND=%%B"
)
set "URL=http://127.0.0.1:%FOUND%"

if "%STATE%"=="ours" (
    echo The Vollna server is already running on %URL%
    start "" "%URL%"
    timeout /t 3 >nul
    exit /b 0
)
if not "%STATE%"=="free" (
    echo No free port found from %PORT_NO% on. Close the program using it, or set PORT to another number.
    pause
    exit /b 1
)
if not "%FOUND%"=="%PORT_NO%" echo Port %PORT_NO% is taken, so the server starts on port %FOUND% instead.

set "PORT=%FOUND%"
set PYTHONUNBUFFERED=1
set PYTHONIOENCODING=utf-8

rem Open the panel in the browser a few seconds after the server starts.
start "" /b cmd /c "timeout /t 3 >nul & start "" "%URL%""

echo Starting the Vollna scraper on %URL%
echo Close this window to stop it.
echo.
"%PY%" %PY_ARGS% server.py

echo.
echo The server has stopped.
pause
