@echo off
setlocal
set "LOG=%APPDATA%\MyCloudServer\logs\server.log"
if exist "%LOG%" (
  start "" notepad.exe "%LOG%"
) else (
  echo My Cloud Server log was not created yet:
  echo %LOG%
  pause
)
