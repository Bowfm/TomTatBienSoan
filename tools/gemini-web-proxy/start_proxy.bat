@echo off
chcp 65001 >nul
setlocal

set "NO_PAUSE=0"
if /i "%~1"=="--no-pause" set "NO_PAUSE=1"

set "DIR=%~dp0"
set "ENV_FILE=%DIR%proxy.env"
set "COOKIES_DIR=%DIR%cookies"
set "ENV_FILE_2=%DIR%proxy2.env"
set "COOKIES_DIR_2=%DIR%cookies2"
set "ENV_FILE_3=%DIR%proxy3.env"
set "COOKIES_DIR_3=%DIR%cookies3"
set "ENV_FILE_4=%DIR%proxy4.env"
set "COOKIES_DIR_4=%DIR%cookies4"
set "IMAGE_NAME=gemini-web-to-api:10m"
set "SRC_DIR=%DIR%src"
set "CONTAINER_NAME=gemini-web-to-api"
set "CONTAINER_NAME_2=gemini-web-to-api-2"
set "CONTAINER_NAME_3=gemini-web-to-api-3"
set "CONTAINER_NAME_4=gemini-web-to-api-4"

if not exist "%COOKIES_DIR%" mkdir "%COOKIES_DIR%"

where docker >nul 2>&1
if not errorlevel 1 goto :check_docker_running
if exist "C:\Program Files\Docker\Docker\resources\bin\docker.exe" set "PATH=C:\Program Files\Docker\Docker\resources\bin;%PATH%"
where docker >nul 2>&1
if not errorlevel 1 goto :check_docker_running
echo [LOI] Khong tim thay lenh docker. Hay kiem tra lai cai dat Docker Desktop.
goto :fail

:check_docker_running
docker info >nul 2>&1
if not errorlevel 1 goto :docker_ready

echo Docker Desktop chua chay. Dang tu dong mo Docker Desktop...
set "DOCKER_EXE="
if exist "%ProgramFiles%\Docker\Docker\Docker Desktop.exe" set "DOCKER_EXE=%ProgramFiles%\Docker\Docker\Docker Desktop.exe"
if not defined DOCKER_EXE if exist "C:\Program Files\Docker\Docker\Docker Desktop.exe" set "DOCKER_EXE=C:\Program Files\Docker\Docker\Docker Desktop.exe"
if not defined DOCKER_EXE if exist "%LocalAppData%\Docker\Docker Desktop.exe" set "DOCKER_EXE=%LocalAppData%\Docker\Docker Desktop.exe"

if not defined DOCKER_EXE goto :docker_not_found

start "" "%DOCKER_EXE%"

set "WAIT_SEC=0"
set "MAX_WAIT_DOCKER=180"

:wait_docker_loop
ping -n 4 127.0.0.1 >nul
set /a WAIT_SEC+=3
docker info >nul 2>&1
if not errorlevel 1 goto :docker_started
echo   Dang cho Docker Desktop san sang (%WAIT_SEC%s / %MAX_WAIT_DOCKER%s)...
if %WAIT_SEC% GEQ %MAX_WAIT_DOCKER% goto :docker_timeout
goto :wait_docker_loop

:docker_not_found
echo [LOI] Khong tim thay Docker Desktop.exe. Hay mo Docker Desktop thu cong roi chay lai.
goto :fail

:docker_timeout
echo [LOI] Qua %MAX_WAIT_DOCKER% giay ma Docker Desktop van chua san sang. Hay kiem tra cua so Docker Desktop.
goto :fail

:docker_started
echo [OK] Docker Desktop da san sang sau %WAIT_SEC% giay!

:docker_ready
if not exist "%ENV_FILE%" if exist "%DIR%proxy.env.example" copy /Y "%DIR%proxy.env.example" "%ENV_FILE%" >nul
if exist "%ENV_FILE%" goto :env_ok
echo [LOI] Khong tim thay file cau hinh: %ENV_FILE%
goto :fail

:env_ok
docker image inspect "%IMAGE_NAME%" >nul 2>&1
if not errorlevel 1 goto :image_ok

echo Chua thay image %IMAGE_NAME%, dang build tu %SRC_DIR% ...
docker build -t "%IMAGE_NAME%" "%SRC_DIR%"
if errorlevel 1 goto :build_failed
goto :image_ok

:build_failed
echo [LOI] Khong build duoc image Docker %IMAGE_NAME%.
goto :fail

:image_ok
set "ANY_FAILED=0"
set "READY_COUNT=0"

call :env_has_cookie_or_session "%ENV_FILE%" "%COOKIES_DIR%"
if errorlevel 1 goto :missing_acc1_cookie
call :start_one_container "%CONTAINER_NAME%" "4981" "%ENV_FILE%" "%COOKIES_DIR%" "Tai khoan #1"
if errorlevel 1 set "ANY_FAILED=1"
goto :check_acc2

:missing_acc1_cookie
echo [CHUA CO COOKIE] File proxy.env dang de trong GEMINI_COOKIES=.
echo   Hay mo tools\gemini-web-proxy\proxy.env, dan gia tri Cookie tu gemini.google.com
echo   vao sau dau "=" o dong GEMINI_COOKIES= roi chay lai start_proxy.bat!
echo   (Muon chay song song 2-4 tai khoan: copy proxy.env.example thanh proxy2.env..proxy4.env)
set "ANY_FAILED=1"

:check_acc2
if not exist "%ENV_FILE_2%" goto :check_acc3
call :env_has_cookie_or_session "%ENV_FILE_2%" "%COOKIES_DIR_2%"
if errorlevel 1 (
    echo [Tai khoan #2] Chua dien GEMINI_COOKIES trong proxy2.env - bo qua.
    goto :check_acc3
)
echo.
call :start_one_container "%CONTAINER_NAME_2%" "4982" "%ENV_FILE_2%" "%COOKIES_DIR_2%" "Tai khoan #2"
if errorlevel 1 set "ANY_FAILED=1"

:check_acc3
if not exist "%ENV_FILE_3%" goto :check_acc4
call :env_has_cookie_or_session "%ENV_FILE_3%" "%COOKIES_DIR_3%"
if errorlevel 1 (
    echo [Tai khoan #3] Chua dien GEMINI_COOKIES trong proxy3.env - bo qua.
    goto :check_acc4
)
echo.
call :start_one_container "%CONTAINER_NAME_3%" "4983" "%ENV_FILE_3%" "%COOKIES_DIR_3%" "Tai khoan #3"
if errorlevel 1 set "ANY_FAILED=1"

:check_acc4
if not exist "%ENV_FILE_4%" goto :finish_all
call :env_has_cookie_or_session "%ENV_FILE_4%" "%COOKIES_DIR_4%"
if errorlevel 1 (
    echo [Tai khoan #4] Chua dien GEMINI_COOKIES trong proxy4.env - bo qua.
    goto :finish_all
)
echo.
call :start_one_container "%CONTAINER_NAME_4%" "4984" "%ENV_FILE_4%" "%COOKIES_DIR_4%" "Tai khoan #4"
if errorlevel 1 set "ANY_FAILED=1"

:finish_all
echo.
echo === Kiem tra trang thai cac container Proxy ===
docker ps --filter "name=gemini-web-to-api"
echo.
if "%ANY_FAILED%"=="0" goto :all_ok
if "%READY_COUNT%"=="0" goto :fail
echo [CANH BAO] %READY_COUNT% tai khoan Proxy da san sang, nhung co tai khoan bi loi o tren.
echo            Hay kiem tra lai cookie cua tai khoan loi neu muon chay song song.
if "%NO_PAUSE%"=="0" pause
exit /b 1

:all_ok
echo [OK] Da khoi dong thanh cong %READY_COUNT% tai khoan Gemini Web Proxy!
if "%NO_PAUSE%"=="0" pause
exit /b 0

:fail
if "%NO_PAUSE%"=="0" pause
exit /b 1

rem ----------------------------------------------------------------------------
rem Subroutine: khoi chay 1 container gemini-web-to-api doc lap
rem   %1 = CONTAINER_NAME, %2 = HOST_PORT, %3 = ENV_FILE, %4 = COOKIES_DIR, %5 = LABEL
rem ----------------------------------------------------------------------------
:start_one_container
set "C_NAME=%~1"
set "C_PORT=%~2"
set "C_ENV=%~3"
set "C_COOKIES=%~4"
set "C_LABEL=%~5"
set "C_URL=http://127.0.0.1:%C_PORT%/openai/v1/models"

if not exist "%C_COOKIES%" mkdir "%C_COOKIES%"
echo [%C_LABEL%] Dang xoa container cu %C_NAME% (neu co)...
docker rm -f "%C_NAME%" >nul 2>&1

echo [%C_LABEL%] Dang khoi chay container %C_NAME% (%IMAGE_NAME%) tren 127.0.0.1:%C_PORT% ...
docker run -d ^
  -p 127.0.0.1:%C_PORT%:4981 ^
  --env-file "%C_ENV%" ^
  -v "%C_COOKIES%:/home/appuser/.cookies" ^
  --tmpfs /tmp:rw,size=512m ^
  --tmpfs /home/appuser/.cache:rw,size=256m ^
  --name "%C_NAME%" ^
  --restart unless-stopped ^
  "%IMAGE_NAME%"
if errorlevel 1 goto :sub_run_failed

echo [%C_LABEL%] Dang cho proxy phan hoi tai 127.0.0.1:%C_PORT% ...
set "PROXY_WAIT=0"
set "MAX_WAIT_PROXY=40"

:sub_wait_loop
ping -n 3 127.0.0.1 >nul
set /a PROXY_WAIT+=2
set "MODELS_OUT="
for /f "delims=" %%m in ('curl.exe -s --max-time 3 "%C_URL%" 2^>nul') do set "MODELS_OUT=%%m"
echo "%MODELS_OUT%" | findstr /C:"\"data\":[" >nul 2>&1
if not errorlevel 1 goto :sub_ready
set "IS_RUNNING="
for /f "delims=" %%r in ('docker inspect -f "{{.State.Running}}" "%C_NAME%" 2^>nul') do set "IS_RUNNING=%%r"
if /i "%IS_RUNNING%"=="false" goto :sub_crashed
echo   [%C_LABEL%] Dang cho proxy nap danh sach model (%PROXY_WAIT%s / %MAX_WAIT_PROXY%s)...
if %PROXY_WAIT% GEQ %MAX_WAIT_PROXY% goto :sub_timeout
goto :sub_wait_loop

:sub_run_failed
echo [LOI] [%C_LABEL%] Khong khoi chay duoc container %C_NAME%.
exit /b 1

:sub_crashed
echo [LOI] [%C_LABEL%] Container %C_NAME% da dung dot ngot khi khoi dong.
echo === Log gan nhat cua %C_NAME% ===
docker logs --tail 20 "%C_NAME%"
exit /b 1

:sub_timeout
echo [LOI] [%C_LABEL%] Container %C_NAME% da chay nhung chua phan hoi HTTP 200 sau %MAX_WAIT_PROXY% giay.
echo === Log gan nhat cua %C_NAME% ===
docker logs --tail 20 "%C_NAME%"
exit /b 1

:sub_ready
set /a READY_COUNT+=1
echo [OK] [%C_LABEL%] San sang tai http://127.0.0.1:%C_PORT%
echo === Danh sach model (%C_LABEL% - :%C_PORT%) ===
curl.exe -s --max-time 5 "%C_URL%"
echo.
exit /b 0

rem ----------------------------------------------------------------------------
rem Subroutine: kiem tra file proxy*.env da dien GEMINI_COOKIES chua (hoac da co pushed-session.json)
rem   Tra ve errorlevel 0 neu co cookie/session, 1 neu dang de trong
rem ----------------------------------------------------------------------------
:env_has_cookie_or_session
set "CHK_ENV=%~1"
set "CHK_CDIR=%~2"
if exist "%CHK_CDIR%\pushed-session.json" exit /b 0
if not exist "%CHK_ENV%" exit /b 1
powershell -NoProfile -Command "$p=$env:CHK_ENV; $ok=$false; foreach($ln in [System.IO.File]::ReadAllLines($p)){ if($ln -match '^\s*(?:export\s+)?GEMINI_COOKIES\s*=\s*(\S+)'){ $ok=$true; break } }; if($ok){ exit 0 } else { exit 1 }" >nul 2>&1
if errorlevel 1 exit /b 1
exit /b 0
