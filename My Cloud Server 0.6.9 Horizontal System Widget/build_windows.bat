@echo off
setlocal
cd /d "%~dp0"
py -m pip install --upgrade pip
if errorlevel 1 goto failed
py -m pip install -r requirements.txt pyinstaller
if errorlevel 1 goto failed
py -c "from config_store import store; from branding import save_brand_assets; save_brand_assets('web/icons', store.get_accent())"
if errorlevel 1 goto failed
py -m PyInstaller --noconfirm --clean --onefile --windowed --name MyCloudServer --icon "web\icons\MyCloudServer.ico" --add-data "web;web" --collect-all uvicorn --collect-all fastapi --collect-all starlette --collect-all pydantic --collect-all multipart --collect-all psutil --collect-all h11 --collect-all anyio --collect-all PIL --collect-all mutagen --hidden-import=cloud_server --hidden-import=config_store --hidden-import=branding --hidden-import=uvicorn.loops.asyncio --hidden-import=uvicorn.protocols.http.h11_impl desktop.py
if errorlevel 1 goto failed
echo.
echo Build finished. EXE: dist\MyCloudServer.exe
echo Keep the EXE running while you use the cloud.
echo Startup diagnostics: %%APPDATA%%\MyCloudServer\logs\server.log
pause
exit /b 0
:failed
echo.
echo Build failed. Read the error above.
pause
exit /b 1
