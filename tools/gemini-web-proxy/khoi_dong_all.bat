@echo off
chcp 65001 >nul
setlocal
title TomTatBienSoan - Docker + Proxy + Web App

set "PROXY_DIR=%~dp0"
for %%I in ("%PROXY_DIR%..\..") do set "ROOT_DIR=%%~fI"
set "PROXY_URL=http://127.0.0.1:4981/openai/v1/models"
set "PROXY_URL_2=http://127.0.0.1:4982/openai/v1/models"
set "PROXY_URL_3=http://127.0.0.1:4983/openai/v1/models"
set "PROXY_URL_4=http://127.0.0.1:4984/openai/v1/models"
set "ENV_FILE_2=%PROXY_DIR%proxy2.env"
set "ENV_FILE_3=%PROXY_DIR%proxy3.env"
set "ENV_FILE_4=%PROXY_DIR%proxy4.env"
set "WEB_URL=http://127.0.0.1:8765"

echo ============================================================================
echo   KHOI DONG TRON GOI: DOCKER + GEMINI WEB PROXY + TOMTATBIENSOAN
echo ============================================================================
echo.

set "PROXY_CODE=000"
for /f "delims=" %%c in ('curl.exe -s --max-time 2 -o NUL -w "%%{http_code}" "%PROXY_URL%" 2^>nul') do set "PROXY_CODE=%%c"

set "PROXY2_OK=1"
call :env_has_cookie_or_session "%ENV_FILE_2%" "%PROXY_DIR%cookies2"
if not errorlevel 1 set "PROXY2_OK=0"
if "%PROXY2_OK%"=="1" goto :check_proxy3
set "PROXY2_CODE=000"
for /f "delims=" %%c in ('curl.exe -s --max-time 2 -o NUL -w "%%{http_code}" "%PROXY_URL_2%" 2^>nul') do set "PROXY2_CODE=%%c"
if "%PROXY2_CODE%"=="200" set "PROXY2_OK=1"

:check_proxy3
set "PROXY3_OK=1"
call :env_has_cookie_or_session "%ENV_FILE_3%" "%PROXY_DIR%cookies3"
if not errorlevel 1 set "PROXY3_OK=0"
if "%PROXY3_OK%"=="1" goto :check_proxy4
set "PROXY3_CODE=000"
for /f "delims=" %%c in ('curl.exe -s --max-time 2 -o NUL -w "%%{http_code}" "%PROXY_URL_3%" 2^>nul') do set "PROXY3_CODE=%%c"
if "%PROXY3_CODE%"=="200" set "PROXY3_OK=1"

:check_proxy4
set "PROXY4_OK=1"
call :env_has_cookie_or_session "%ENV_FILE_4%" "%PROXY_DIR%cookies4"
if not errorlevel 1 set "PROXY4_OK=0"
if "%PROXY4_OK%"=="1" goto :check_web_code
set "PROXY4_CODE=000"
for /f "delims=" %%c in ('curl.exe -s --max-time 2 -o NUL -w "%%{http_code}" "%PROXY_URL_4%" 2^>nul') do set "PROXY4_CODE=%%c"
if "%PROXY4_CODE%"=="200" set "PROXY4_OK=1"

:check_web_code
set "WEB_CODE=000"
for /f "delims=" %%c in ('curl.exe -s --max-time 2 -o NUL -w "%%{http_code}" "%WEB_URL%/" 2^>nul') do set "WEB_CODE=%%c"

if "%WEB_CODE%"=="200" goto :web_already_up

echo [1/2] Dang kiem tra / khoi dong Docker Desktop va Gemini Web Proxy...
call "%PROXY_DIR%start_proxy.bat" --no-pause
if errorlevel 1 goto :proxy_failed

:start_web
echo.
echo [2/2] Dang khoi dong giao dien Web TomTatBienSoan...
cd /d "%ROOT_DIR%"
call "%ROOT_DIR%\khoi_dong.bat"
exit /b %errorlevel%

:proxy_failed
echo.
echo [CANH BAO] Khong khoi dong duoc day du Docker Desktop hoac Gemini Web Proxy.
choice /C YN /N /M "Ban van muon mo giao dien Web TomTatBienSoan? [Y/N]: "
if errorlevel 2 exit /b 1
goto :start_web

:web_already_up
if not "%PROXY_CODE%"=="200" goto :web_up_need_proxy
if not "%PROXY2_OK%"=="1" goto :web_up_need_proxy
if not "%PROXY3_OK%"=="1" goto :web_up_need_proxy
if not "%PROXY4_OK%"=="1" goto :web_up_need_proxy
goto :all_already_up

:web_up_need_proxy
echo [1/2] Giao dien Web (8765) dang chay san, nhung Proxy chua du container san sang.
echo       Dang khoi dong Docker Desktop va Gemini Web Proxy...
call "%PROXY_DIR%start_proxy.bat" --no-pause
if errorlevel 1 goto :web_up_proxy_failed

echo.
echo [2/2] Proxy da san sang! Dang mo lai giao dien Web tai %WEB_URL% ...
start "" "%WEB_URL%"
timeout /t 3 /nobreak >nul
exit /b 0

:web_up_proxy_failed
echo.
echo [LOI] Khong khoi dong duoc day du Docker/Proxy.
pause
exit /b 1

:all_already_up
echo [OK] Ca Gemini Web Proxy va giao dien Web (8765) deu dang chay san!
echo      (Neu ban vua sua cookie trong proxy.env..proxy4.env, hay chay rieng start_proxy.bat de nap lai.)
echo.
echo Dang mo trinh duyet tai %WEB_URL% ...
start "" "%WEB_URL%"
timeout /t 3 /nobreak >nul
exit /b 0

:env_has_cookie_or_session
set "CHK_ENV=%~1"
set "CHK_CDIR=%~2"
if exist "%CHK_CDIR%\pushed-session.json" exit /b 0
if not exist "%CHK_ENV%" exit /b 1
powershell -NoProfile -Command "$p=$env:CHK_ENV; $ok=$false; foreach($ln in [System.IO.File]::ReadAllLines($p)){ if($ln -match '^\s*(?:export\s+)?GEMINI_COOKIES\s*=\s*(\S+)'){ $ok=$true; break } }; if($ok){ exit 0 } else { exit 1 }" >nul 2>&1
if errorlevel 1 exit /b 1
exit /b 0
