@echo off
setlocal
set "TS=%ProgramFiles%\Tailscale\tailscale.exe"
if exist "%TS%" goto use_full_path
where tailscale >nul 2>nul
if not errorlevel 1 goto use_path
echo Tailscale.exe was not found. Install Tailscale or check its installation path.
pause
exit /b 1

:use_full_path
"%TS%" serve --bg 8765
goto show_status

:use_path
tailscale serve --bg 8765

:show_status
echo.
echo Current Tailscale Serve status:
if exist "%TS%" ("%TS%" serve status) else (tailscale serve status)
echo.
echo Keep My Cloud Server running. Do not enable Funnel or router port forwarding.
pause
