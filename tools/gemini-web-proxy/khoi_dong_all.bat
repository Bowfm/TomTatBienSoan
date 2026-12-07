@echo off
chcp 65001 >nul
setlocal
title TomTatBienSoan - Docker + Proxy + Chrome DBSC + Web App

set "PROXY_DIR=%~dp0"
set "PROXY_DIR_ARG=%PROXY_DIR:~0,-1%"
for %%I in ("%PROXY_DIR%..\..") do set "ROOT_DIR=%%~fI"
set "PY_EXE=%ROOT_DIR%\.venv\Scripts\python.exe"
set "WEB_URL=http://127.0.0.1:8765"

echo ============================================================================
echo   KHOI DONG 1-CLICK: DOCKER + PROXY + CHROME DBSC + TOMTATBIENSOAN
echo ============================================================================
echo.

set "CONFIGURED_SLOTS=0"
set "ALL_CONTAINERS_UP=1"
set "ALL_MODELS_READY=1"
call :check_proxy_slot "1" "4981" "proxy.env" "cookies"
call :check_proxy_slot "2" "4982" "proxy2.env" "cookies2"
call :check_proxy_slot "3" "4983" "proxy3.env" "cookies3"
call :check_proxy_slot "4" "4984" "proxy4.env" "cookies4"
call :check_proxy_slot "5" "4985" "proxy5.env" "cookies5"
call :check_proxy_slot "6" "4986" "proxy6.env" "cookies6"
call :check_proxy_slot "7" "4987" "proxy7.env" "cookies7"
call :check_proxy_slot "8" "4988" "proxy8.env" "cookies8"

set "WEB_CODE=000"
for /f "delims=" %%c in ('curl.exe -s --max-time 2 -o NUL -w "%%{http_code}" "%WEB_URL%/" 2^>nul') do set "WEB_CODE=%%c"

if "%CONFIGURED_SLOTS%"=="0" goto :need_start_proxy
if "%ALL_CONTAINERS_UP%"=="0" goto :need_start_proxy
if not exist "%PY_EXE%" goto :after_image_refresh_check
set "PYTHONPATH=%ROOT_DIR%\src"
"%PY_EXE%" -u -c "import sys; from tomtat.proxy_sync import cli_check_refresh; sys.exit(cli_check_refresh())" --proxy-dir "%PROXY_DIR_ARG%"
if errorlevel 1 goto :need_rebuild_proxy
:after_image_refresh_check
if "%ALL_MODELS_READY%"=="0" goto :containers_up_sync_chrome
goto :containers_and_models_ready

:need_rebuild_proxy
echo [1/2] Phat hien ma nguon Docker Proxy da cap nhat. Dang tu dong build lai image va khoi dong lai container...
call "%PROXY_DIR%start_proxy.bat" --no-pause
if errorlevel 1 goto :proxy_failed
goto :after_proxy_ready

:need_start_proxy
echo [1/2] Dang khoi dong Docker Desktop, cac container Proxy va tu dong dong bo Chrome DBSC...
call "%PROXY_DIR%start_proxy.bat" --no-pause
if errorlevel 1 goto :proxy_failed
goto :after_proxy_ready

:containers_up_sync_chrome
echo [1/2] Cac container Proxy dang bat san nhung chua du model (cookie co the da het han).
if not exist "%PY_EXE%" goto :need_start_proxy
echo       Dang tu dong mo Chrome profile de lam moi DBSC va day cookie tuoi...
set "PYTHONPATH=%ROOT_DIR%\src"
"%PY_EXE%" -c "import sys; from tomtat.services.proxy_chrome_sync import main; sys.exit(main())" --proxy-dir "%PROXY_DIR_ARG%" --wait 40
if errorlevel 1 goto :proxy_failed
goto :after_proxy_ready

:containers_and_models_ready
if not exist "%PY_EXE%" goto :after_proxy_ready
echo [1/2] Ca %CONFIGURED_SLOTS% container Proxy dang chay san. Dang kiem tra do tuoi cookie DBSC...
set "PYTHONPATH=%ROOT_DIR%\src"
"%PY_EXE%" -c "import sys; from tomtat.services.proxy_chrome_sync import main; sys.exit(main())" --proxy-dir "%PROXY_DIR_ARG%" --if-stale 2700 --wait 25
goto :after_proxy_ready

:after_proxy_ready
if "%WEB_CODE%"=="200" goto :web_already_up
echo.
echo [2/2] Dang khoi dong giao dien Web TomTatBienSoan...
cd /d "%ROOT_DIR%"
call "%ROOT_DIR%\khoi_dong.bat"
exit /b %errorlevel%

:web_already_up
echo.
echo [OK] Ca Gemini Web Proxy (Chrome DBSC) va giao dien Web (8765) deu da san sang!
echo Dang mo trinh duyet tai %WEB_URL% ...
start "" "%WEB_URL%"
timeout /t 2 /nobreak >nul
exit /b 0

:proxy_failed
if "%WEB_CODE%"=="200" goto :web_up_proxy_failed
echo.
echo [CANH BAO] Khong khoi dong hoac dong bo duoc day du Docker / Gemini Web Proxy.
choice /C YN /N /M "Ban van muon mo giao dien Web TomTatBienSoan? [Y/N]: "
if errorlevel 2 exit /b 1
echo.
echo [2/2] Dang khoi dong giao dien Web TomTatBienSoan...
cd /d "%ROOT_DIR%"
call "%ROOT_DIR%\khoi_dong.bat"
exit /b %errorlevel%

:web_up_proxy_failed
echo.
echo [LOI] Khong khoi dong hoac dong bo duoc day du Docker/Proxy.
pause
exit /b 1

:check_proxy_slot
set "CS_PORT=%~2"
set "CS_ENV=%PROXY_DIR%%~3"
set "CS_CDIR=%PROXY_DIR%%~4"
call :env_has_cookie_or_session "%CS_ENV%" "%CS_CDIR%"
if errorlevel 1 exit /b 0
set /a CONFIGURED_SLOTS+=1
set "CS_HCODE=000"
for /f "delims=" %%c in ('curl.exe -s --max-time 2 -o NUL -w "%%{http_code}" "http://127.0.0.1:%CS_PORT%/health" 2^>nul') do set "CS_HCODE=%%c"
if not "%CS_HCODE%"=="200" goto :slot_down
set "CS_MODELS="
for /f "delims=" %%m in ('curl.exe -s --max-time 2 "http://127.0.0.1:%CS_PORT%/openai/v1/models" 2^>nul') do set "CS_MODELS=%%m"
echo "%CS_MODELS%" | findstr /C:"\"data\":[" >nul 2>&1
if errorlevel 1 set "ALL_MODELS_READY=0"
exit /b 0

:slot_down
set "ALL_CONTAINERS_UP=0"
set "ALL_MODELS_READY=0"
exit /b 0

:env_has_cookie_or_session
set "CHK_ENV=%~1"
set "CHK_CDIR=%~2"
if exist "%CHK_CDIR%\pushed-session.json" exit /b 0
if not exist "%CHK_ENV%" exit /b 1
powershell -NoProfile -Command "$p=$env:CHK_ENV; $ok=$false; foreach($ln in [System.IO.File]::ReadAllLines($p)){ if($ln -match '^\s*(?:export\s+)?GEMINI_COOKIES\s*=\s*(\S+)'){ $ok=$true; break } }; if($ok){ exit 0 } else { exit 1 }" >nul 2>&1
if errorlevel 1 exit /b 1
exit /b 0
