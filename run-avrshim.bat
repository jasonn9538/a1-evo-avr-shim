@echo off
setlocal
title A1 Evo AVR Shim

echo ============================================================
echo  A1 Evo Express - AVR connection shim
echo ============================================================
echo.

set "AVRIP=%~1"
if "%AVRIP%"=="" set /p "AVRIP=Receiver IP address (leave blank to search for it): "

echo.
echo  Leave this window OPEN while you run A1 Evo Express.
echo.
echo  When the app asks for the AV Receiver IP address, enter:
echo.
echo         127.0.0.1
echo.
echo  ^(not the receiver's own address - that bypasses the fix^)
echo.
echo ============================================================
echo.

set "PY="
for %%C in (python.exe py.exe) do if not defined PY for /f "delims=" %%P in ('where %%C 2^>nul') do if not defined PY set "PY=%%P"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python310\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python310\python.exe"

if not defined PY (
    echo Could not find Python. Install it from https://www.python.org/downloads/
    pause
    exit /b 1
)

if "%AVRIP%"=="" (
    echo No address given - searching for your receiver...
    echo.
    "%PY%" "%~dp0avrshim.py"
) else (
    "%PY%" "%~dp0avrshim.py" "%AVRIP%"
)

echo.
echo Shim stopped. Press any key to close.
pause >nul
