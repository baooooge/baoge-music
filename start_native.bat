@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
set "ROOT_DIR=%~dp0"
if "%ROOT_DIR:~-1%"=="\" set "ROOT_DIR=%ROOT_DIR:~0,-1%"

if /i "%~1"=="--run-pot" goto :RUN_POT
if /i "%~1"=="--run-lavalink" goto :RUN_LAVALINK
if /i "%~1"=="--run-bot" goto :RUN_BOT
if /i "%~1"=="--dry-run" goto :DRY_RUN

cd /d "%ROOT_DIR%"
call :DETECT_POT

where wt >nul 2>&1
if %errorlevel% equ 0 (
    if "!POT_ON!"=="1" (
        wt.exe -w new new-tab --title "BaoGe Music Bot" --suppressApplicationTitle -d "%ROOT_DIR%" cmd /k "%~nx0" --run-bot ; new-tab --title "BaoGe Lavalink 4.2" --suppressApplicationTitle -d "%ROOT_DIR%" cmd /k "%~nx0" --run-lavalink ; new-tab --title "BaoGe PoToken Provider" --suppressApplicationTitle -d "%ROOT_DIR%" cmd /k "%~nx0" --run-pot ; focus-tab -t 0
    ) else (
        wt.exe -w new new-tab --title "BaoGe Music Bot" --suppressApplicationTitle -d "%ROOT_DIR%" cmd /k "%~nx0" --run-bot ; new-tab --title "BaoGe Lavalink 4.2" --suppressApplicationTitle -d "%ROOT_DIR%" cmd /k "%~nx0" --run-lavalink ; focus-tab -t 0
    )
    exit /b 0
)

if "!POT_ON!"=="1" (
    start "BaoGe PoToken Provider" cmd /k ""%~f0" --run-pot"
)
start "BaoGe Lavalink 4.2" cmd /k ""%~f0" --run-lavalink"
goto :RUN_BOT

:DRY_RUN
cd /d "%ROOT_DIR%"
call :DETECT_POT
set "WT_AVAILABLE=0"
where wt >nul 2>&1
if %errorlevel% equ 0 set "WT_AVAILABLE=1"
echo ROOT_DIR=%ROOT_DIR%
echo POT_ON=%POT_ON%
echo WT_AVAILABLE=%WT_AVAILABLE%
if "!POT_ON!"=="1" (
    echo WT_CMD=wt.exe -w new new-tab --title "BaoGe Music Bot" --suppressApplicationTitle -d "%ROOT_DIR%" cmd /k "%~nx0" --run-bot ; new-tab --title "BaoGe Lavalink 4.2" --suppressApplicationTitle -d "%ROOT_DIR%" cmd /k "%~nx0" --run-lavalink ; new-tab --title "BaoGe PoToken Provider" --suppressApplicationTitle -d "%ROOT_DIR%" cmd /k "%~nx0" --run-pot ; focus-tab -t 0
) else (
    echo WT_CMD=wt.exe -w new new-tab --title "BaoGe Music Bot" --suppressApplicationTitle -d "%ROOT_DIR%" cmd /k "%~nx0" --run-bot ; new-tab --title "BaoGe Lavalink 4.2" --suppressApplicationTitle -d "%ROOT_DIR%" cmd /k "%~nx0" --run-lavalink ; focus-tab -t 0
)
exit /b 0

:DETECT_POT
set "POT_ON=1"
if exist "%ROOT_DIR%\.env" (
    for /f "usebackq tokens=1,* delims==" %%A in ("%ROOT_DIR%\.env") do (
        set "K=%%A"
        set "V=%%B"
        set "K=!K: =!"
        if not "!K:~0,1!"=="#" if /i "!K!"=="POT_ENABLED" (
            set "V=!V:"=!"
            set "V=!V:'=!"
            set "V=!V: =!"
            if /i "!V!"=="false" set "POT_ON=0"
            if /i "!V!"=="0" set "POT_ON=0"
            if /i "!V!"=="no" set "POT_ON=0"
        )
    )
)
where node >nul 2>&1
if %errorlevel% neq 0 set "POT_ON=0"
exit /b 0

:RUN_POT
if not exist "%ROOT_DIR%\pot-provider" mkdir "%ROOT_DIR%\pot-provider"
cd /d "%ROOT_DIR%\pot-provider"
where node >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Node.js not found in PATH. Cannot start PoToken provider.
    pause
    exit /b 1
)
if not exist "%ROOT_DIR%\pot-provider\bgutil\server\build\main.js" (
    echo [PoToken] First-time setup: cloning and building bgutil-ytdlp-pot-provider...
    if not exist "%ROOT_DIR%\pot-provider\bgutil" (
        git clone --depth 1 --branch 2.0.2 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git "%ROOT_DIR%\pot-provider\bgutil"
        if !errorlevel! neq 0 (
            echo [PoToken] Tag 2.0.2 clone failed, cloning default branch...
            git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git "%ROOT_DIR%\pot-provider\bgutil"
        )
    )
    if exist "%ROOT_DIR%\pot-provider\bgutil\server\package.json" (
        pushd "%ROOT_DIR%\pot-provider\bgutil\server"
        call npm.cmd ci
        call npx.cmd tsc
        popd
    )
)
if not exist "%ROOT_DIR%\pot-provider\bgutil\server\build\main.js" (
    echo [ERROR] PoToken server entrypoint not found: %ROOT_DIR%\pot-provider\bgutil\server\build\main.js
    pause
    exit /b 1
)
echo Starting BaoGe PoToken Provider on http://127.0.0.1:4416 ...
node "%ROOT_DIR%\pot-provider\bgutil\server\build\main.js" --host 127.0.0.1 --port 4416
exit /b %errorlevel%

:RUN_LAVALINK
cd /d "%ROOT_DIR%\lavalink"
set "JAVA_BIN="
where java >nul 2>&1
if %errorlevel% equ 0 (
    set "JAVA_BIN=java"
) else (
    for /d %%D in ("C:\Program Files\Eclipse Adoptium\jre-21*") do (
        if exist "%%~D\bin\java.exe" set "JAVA_BIN=%%~D\bin\java.exe"
    )
    if "!JAVA_BIN!"=="" if exist "%ROOT_DIR%\lavalink\jre\bin\java.exe" (
        set "JAVA_BIN=%ROOT_DIR%\lavalink\jre\bin\java.exe"
    )
)
if "!JAVA_BIN!"=="" (
    echo [ERROR] Java 21+ not found. Please install Eclipse Temurin JRE 21.
    pause
    exit /b 1
)
if not exist "%ROOT_DIR%\lavalink\Lavalink.jar" (
    echo [ERROR] Lavalink.jar not found in %ROOT_DIR%\lavalink
    pause
    exit /b 1
)
echo Starting BaoGe Lavalink 4.2 using "!JAVA_BIN!"...
"!JAVA_BIN!" -Xms256m -Xmx1024m -XX:+UseZGC -XX:SoftMaxHeapSize=512m -Dfile.encoding=UTF-8 -Dsun.stdout.encoding=UTF-8 -Dsun.stderr.encoding=UTF-8 -jar "%ROOT_DIR%\lavalink\Lavalink.jar"
exit /b %errorlevel%

:RUN_BOT
cd /d "%ROOT_DIR%"
call :DETECT_POT
if not "!POT_ON!"=="1" goto :BOT_SKIP_POT
echo [1/3] Waiting for PoToken Provider...
powershell -NoProfile -Command "$url='http://127.0.0.1:4416'; if (Test-Path '.env') { foreach ($line in Get-Content '.env') { if ($line -match '^\s*POT_PROVIDER_URL\s*=\s*(.+)$') { $url=$Matches[1].Trim().Trim([char]34,[char]39) } } }; if ($url -match '://bgutil-provider:') { $url=$url -replace '://bgutil-provider:', '://127.0.0.1:' }; $pingUrl=($url.TrimEnd('/') + '/ping'); $deadline=(Get-Date).AddSeconds(12); while ((Get-Date) -lt $deadline) { try { $r=Invoke-WebRequest -Uri $pingUrl -UseBasicParsing -TimeoutSec 2; if ($r.StatusCode -eq 200) { Write-Host 'PoToken Provider ready.'; exit 0 } } catch {}; Start-Sleep -Seconds 1 }; Write-Host 'PoToken Provider not ready yet, continuing anyway...'; exit 0"
goto :BOT_WAIT_LAVALINK

:BOT_SKIP_POT
echo [1/3] PoToken Provider disabled or Node.js unavailable; skipping.

:BOT_WAIT_LAVALINK
echo [2/3] Waiting for Lavalink...
powershell -NoProfile -Command "$uri='http://127.0.0.1:2333'; $pw='youshallnotpass'; if (Test-Path '.env') { foreach ($line in Get-Content '.env') { if ($line -match '^\s*LAVALINK_URI\s*=\s*(.+)$') { $uri=$Matches[1].Trim().Trim([char]34,[char]39) } elseif ($line -match '^\s*LAVALINK_PASSWORD\s*=\s*(.+)$') { $pw=$Matches[1].Trim().Trim([char]34,[char]39) } } }; $verUrl=($uri.TrimEnd('/') + '/version'); $deadline=(Get-Date).AddSeconds(45); while ((Get-Date) -lt $deadline) { try { $r=Invoke-WebRequest -Uri $verUrl -Headers @{Authorization=$pw} -UseBasicParsing -TimeoutSec 2; if ($r.StatusCode -eq 200) { Write-Host ('Lavalink ready: ' + $r.Content); exit 0 } } catch {}; Start-Sleep -Seconds 1 }; Write-Host 'Lavalink startup timed out, continuing anyway...'; exit 0"
echo [3/3] Starting BaoGe Music Bot...
python -u bot/main.py
