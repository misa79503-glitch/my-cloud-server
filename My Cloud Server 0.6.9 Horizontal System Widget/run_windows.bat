@echo off
setlocal
cd /d "%~dp0"
REM Skip pip/network work on normal launches when all required modules are already installed.
py -c "import fastapi, uvicorn, multipart, psutil, PIL, mutagen, h11" >nul 2>&1
if errorlevel 1 (
  echo Installing missing My Cloud Server dependencies...
  py -m pip install -r requirements.txt
  if errorlevel 1 (
    echo Failed to install dependencies.
    pause
    exit /b 1
  )
)
py desktop.py
if errorlevel 1 pause
