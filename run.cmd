@echo off
rem Run the case screening with a working Python interpreter (3.10 or newer).
rem
rem Why this exists: on Windows the python.exe under
rem   %LOCALAPPDATA%\Microsoft\WindowsApps\
rem is a Microsoft Store redirector. When Store Python is not installed it
rem exits silently, so "python run.py ..." looks like nothing happened.
rem This script resolves a real interpreter and checks its version first.
setlocal

set "PY="
call :try "C:\Users\28564\.workbuddy\binaries\python\versions\3.13.12\python.exe"
call :try "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
call :try "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
call :try "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
call :try "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
call :try "%ProgramFiles%\Python313\python.exe"
call :try "%ProgramFiles%\Python312\python.exe"
call :try "%ProgramFiles%\Python311\python.exe"
call :try "%ProgramFiles%\Python310\python.exe"

if not defined PY (
  echo [run.cmd] No Python 3.10 or newer found.
  echo [run.cmd] Install one from python.org, then add its path to the candidate list in this file.
  exit /b 1
)

"%PY%" "%~dp0run.py" %*
exit /b %ERRORLEVEL%

:try
if defined PY exit /b 0
if not exist %~1 exit /b 0
"%~1" -c "import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>nul
if errorlevel 1 exit /b 0
set "PY=%~1"
exit /b 0
