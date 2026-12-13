@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
set "ROOT_DIR=%~dp0"
if "%ROOT_DIR:~-1%"=="\" set "ROOT_DIR=%ROOT_DIR:~0,-1%"

if /i "%~1"=="--run-pot" goto :RUN_POT
if /i "%~1"=="--run-lavalink" goto :RUN_LAVALINK
if /i "%~1"=="--run-bot" goto :RUN_BOT
if /i "%~1"=="--run-bot2" goto :RUN_BOT2
if /i "%~1"=="--dry-run" goto :DRY_RUN

cd /d "%ROOT_DIR%"
call :DETECT_POT
call :DETECT_LAVALINK
call :DETECT_BOT2
call :BUILD_WT_CMD

where wt >nul 2>&1
if %errorlevel% equ 0 (
    !WT_CMD!
    exit /b 0
)

if "!POT_ON!"=="1" (
    start "BaoGe PoToken Provider" cmd /k ""%~f0" --run-pot"
)
if "!BOT2_ON!"=="1" (
    start "BaoGe Music Bot 2" cmd /k ""%~f0" --run-bot2"
)
if "!LL_ON!"=="1" (
    start "BaoGe Lavalink 4.2" cmd /k ""%~f0" --run-lavalink"
)
goto :RUN_BOT

:DRY_RUN
cd /d "%ROOT_DIR%"
call :DETECT_POT
call :DETECT_LAVALINK
call :DETECT_BOT2
call :BUILD_WT_CMD
set "WT_AVAILABLE=0"
where wt >nul 2>&1
if %errorlevel% equ 0 set "WT_AVAILABLE=1"
echo ROOT_DIR=%ROOT_DIR%
echo POT_ON=%POT_ON%
echo LL_ON=%LL_ON%
echo BOT2_ON=%BOT2_ON%
echo WT_AVAILABLE=%WT_AVAILABLE%
echo WT_CMD=!WT_CMD!
exit /b 0

:BUILD_WT_CMD
set "WT_CMD=wt.exe -w new new-tab --title "BaoGe Music Bot" --suppressApplicationTitle -d "%ROOT_DIR%" cmd /k "%~nx0" --run-bot"
if "!BOT2_ON!"=="1" (
    set "WT_CMD=!WT_CMD! ; new-tab --title "BaoGe Music Bot 2" --suppressApplicationTitle -d "%ROOT_DIR%" cmd /k "%~nx0" --run-bot2"
)
if "!LL_ON!"=="1" (
    set "WT_CMD=!WT_CMD! ; new-tab --title "BaoGe Lavalink 4.2" --suppressApplicationTitle -d "%ROOT_DIR%" cmd /k "%~nx0" --run-lavalink"
)
if "!POT_ON!"=="1" (
    set "WT_CMD=!WT_CMD! ; new-tab --title "BaoGe PoToken Provider" --suppressApplicationTitle -d "%ROOT_DIR%" cmd /k "%~nx0" --run-pot"
)
set "WT_CMD=!WT_CMD! ; focus-tab -t 0"
exit /b 0

:DETECT_BOT2
set "BOT2_ON=0"
set "BOT2_UNIFIED=0"
for /f "usebackq delims=" %%V in (`powershell -NoProfile -Command "$v='0'; if (Test-Path '%ROOT_DIR%\.env') { foreach ($line in Get-Content '%ROOT_DIR%\.env') { if ($line -match '^\s*DISCORD_TOKEN_BOT2\s*=\s*([^#\r\n]+)') { $raw=$Matches[1].Trim().Trim([char]34,[char]39); if ($raw -and -not $raw.StartsWith('your_')) { $v='1' } } } }; Write-Output $v"`) do (
    set "BOT2_UNIFIED=%%V"
)
if "!BOT2_UNIFIED!"=="1" set "BOT2_ON=1"
if exist "%ROOT_DIR%\.env.bot2" set "BOT2_ON=1"
exit /b 0

:DETECT_LAVALINK
set "LL_ON=1"
for /f "usebackq delims=" %%V in (`powershell -NoProfile -Command "$v='1'; if (Test-Path '%ROOT_DIR%\.env') { foreach ($line in Get-Content '%ROOT_DIR%\.env') { if ($line -match '^\s*LAVALINK_ENABLED\s*=\s*([^#\r\n]+)') { $raw=$Matches[1].Trim().Trim([char]34,[char]39).ToLower(); if ($raw -in @('false','0','no')) { $v='0' } else { $v='1' } } } }; Write-Output $v"`) do (
    set "LL_ON=%%V"
)
exit /b 0

:DETECT_POT
set "POT_ON=1"
for /f "usebackq delims=" %%V in (`powershell -NoProfile -Command "$v='1'; if (Test-Path '%ROOT_DIR%\.env') { foreach ($line in Get-Content '%ROOT_DIR%\.env') { if ($line -match '^\s*POT_ENABLED\s*=\s*([^#\r\n]+)') { $raw=$Matches[1].Trim().Trim([char]34,[char]39).ToLower(); if ($raw -in @('false','0','no')) { $v='0' } else { $v='1' } } } }; Write-Output $v"`) do (
    set "POT_ON=%%V"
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
for /f "usebackq delims=" %%V in (`powershell -NoProfile -Command "$v=(& node -v 2>$null); if ($v -match '^v?(\d+)') { [int]$Matches[1] } else { 0 }"`) do set "NODE_MAJOR=%%V"
if !NODE_MAJOR! lss 22 (
    echo [WARNING] Node.js v22+ is recommended for bgutil PoToken provider ^(detected major: !NODE_MAJOR!^).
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
        if !errorlevel! neq 0 (
            popd
            echo [ERROR] npm.cmd ci failed while building PoToken provider.
            pause
            exit /b 1
        )
        call npx.cmd tsc
        if !errorlevel! neq 0 (
            popd
            echo [ERROR] npx.cmd tsc failed while building PoToken provider.
            pause
            exit /b 1
        )
        popd
    )
)
if not exist "%ROOT_DIR%\pot-provider\bgutil\server\build\main.js" (
    echo [ERROR] PoToken server entrypoint not found: %ROOT_DIR%\pot-provider\bgutil\server\build\main.js
    pause
    exit /b 1
)
set "POT_CRASH_STREAK=0"
:POT_LOOP
for /f %%T in ('powershell -NoProfile -Command "[DateTimeOffset]::UtcNow.ToUnixTimeSeconds()"') do set "POT_T0=%%T"
echo Starting BaoGe PoToken Provider on http://127.0.0.1:4416 ...
node "%ROOT_DIR%\pot-provider\bgutil\server\build\main.js" --host 127.0.0.1 --port 4416
set "POT_RC=!errorlevel!"
if "!POT_RC!"=="0" exit /b 0
if "!POT_RC!"=="-1073741510" exit /b 0
if "!POT_RC!"=="3221225786" exit /b 0
for /f %%T in ('powershell -NoProfile -Command "[DateTimeOffset]::UtcNow.ToUnixTimeSeconds()"') do set /a "POT_UPTIME=%%T - !POT_T0!"
if !POT_UPTIME! geq 60 set "POT_CRASH_STREAK=0"
set /a "POT_CRASH_STREAK+=1"
if !POT_CRASH_STREAK! geq 5 (
    echo [Crash Guard] PoToken Provider crashed !POT_CRASH_STREAK! times rapidly; stopping loop.
    pause
    exit /b !POT_RC!
)
set "POT_WAIT=3"
if !POT_CRASH_STREAK! equ 2 set "POT_WAIT=10"
if !POT_CRASH_STREAK! equ 3 set "POT_WAIT=30"
if !POT_CRASH_STREAK! geq 4 set "POT_WAIT=60"
echo [Crash Guard] PoToken Provider exited with code !POT_RC!; restarting in !POT_WAIT!s...
timeout /t !POT_WAIT! /nobreak >nul
goto :POT_LOOP

:RUN_LAVALINK
cd /d "%ROOT_DIR%\lavalink"
set "JAVA_BIN="
for /d %%D in ("C:\Program Files\Eclipse Adoptium\jre-21*" "C:\Program Files\Eclipse Adoptium\jdk-21*") do (
    if "!JAVA_BIN!"=="" if exist "%%~D\bin\java.exe" set "JAVA_BIN=%%~D\bin\java.exe"
)
if "!JAVA_BIN!"=="" if exist "%ROOT_DIR%\lavalink\jre\bin\java.exe" (
    set "JAVA_BIN=%ROOT_DIR%\lavalink\jre\bin\java.exe"
)
if not "!JAVA_BIN!"=="" goto :JAVA_FOUND
where java >nul 2>&1
if !errorlevel! neq 0 goto :JAVA_FOUND
for /f "usebackq delims=" %%V in (`powershell -NoProfile -Command "$v=(& java -version 2>&1 | Out-String); if ($v -match '(?:version|openjdk)\s+\D*(\d+)') { [int]$Matches[1] } else { 0 }"`) do (
    if %%V geq 21 set "JAVA_BIN=java"
)
:JAVA_FOUND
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
set "LL_CRASH_STREAK=0"
:LAVALINK_LOOP
for /f %%T in ('powershell -NoProfile -Command "[DateTimeOffset]::UtcNow.ToUnixTimeSeconds()"') do set "LL_T0=%%T"
echo Starting BaoGe Lavalink 4.2 using "!JAVA_BIN!"...
"!JAVA_BIN!" -Xms256m -Xmx1024m -XX:+UseZGC -XX:SoftMaxHeapSize=512m -Dfile.encoding=UTF-8 -Dsun.stdout.encoding=UTF-8 -Dsun.stderr.encoding=UTF-8 -jar "%ROOT_DIR%\lavalink\Lavalink.jar"
set "LL_RC=!errorlevel!"
if "!LL_RC!"=="0" exit /b 0
if "!LL_RC!"=="-1073741510" exit /b 0
if "!LL_RC!"=="3221225786" exit /b 0
for /f %%T in ('powershell -NoProfile -Command "[DateTimeOffset]::UtcNow.ToUnixTimeSeconds()"') do set /a "LL_UPTIME=%%T - !LL_T0!"
if !LL_UPTIME! geq 60 set "LL_CRASH_STREAK=0"
set /a "LL_CRASH_STREAK+=1"
if !LL_CRASH_STREAK! geq 5 (
    echo [Crash Guard] Lavalink crashed !LL_CRASH_STREAK! times rapidly; stopping loop.
    pause
    exit /b !LL_RC!
)
set "LL_WAIT=3"
if !LL_CRASH_STREAK! equ 2 set "LL_WAIT=10"
if !LL_CRASH_STREAK! equ 3 set "LL_WAIT=30"
if !LL_CRASH_STREAK! geq 4 set "LL_WAIT=60"
echo [Crash Guard] Lavalink exited with code !LL_RC!; restarting in !LL_WAIT!s...
timeout /t !LL_WAIT! /nobreak >nul
goto :LAVALINK_LOOP

:RUN_BOT2
call :DETECT_BOT2
set "BOT_ENV_FILE="
set "BOT_INSTANCE_ID=bot2"
set "AUDIO_BRIDGE_PORT="
set "POT_LAVALINK_PUSH_ENABLED="
if "!BOT2_UNIFIED!"=="1" (
    set "AUDIO_BRIDGE_PORT=8766"
    set "POT_LAVALINK_PUSH_ENABLED=false"
) else if exist "%ROOT_DIR%\.env.bot2" (
    set "BOT_ENV_FILE=%ROOT_DIR%\.env.bot2"
)
set "BOT_LABEL=BaoGe Music Bot 2"
goto :RUN_BOT_COMMON

:RUN_BOT
set "BOT_ENV_FILE="
set "BOT_INSTANCE_ID="
set "AUDIO_BRIDGE_PORT="
set "POT_LAVALINK_PUSH_ENABLED="
set "BOT_LABEL=BaoGe Music Bot"

:RUN_BOT_COMMON
cd /d "%ROOT_DIR%"
where python >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Python not found in PATH. Cannot start !BOT_LABEL!.
    pause
    exit /b 1
)
set "BOT_CRASH_STREAK=0"
set "BOT_HOT_STREAK=0"
call :DETECT_POT
call :DETECT_LAVALINK
if not "!POT_ON!"=="1" goto :BOT_SKIP_POT
if not "!BOT_ENV_FILE!"=="" goto :BOT_SKIP_POT
if /i "!BOT_INSTANCE_ID!"=="bot2" goto :BOT_SKIP_POT
echo [1/3] Waiting for PoToken Provider...
powershell -NoProfile -Command "$url='http://127.0.0.1:4416'; if (Test-Path '.env') { foreach ($line in Get-Content '.env') { if ($line -match '^\s*POT_PROVIDER_URL\s*=\s*([^#\r\n]+)') { $url=$Matches[1].Trim().Trim([char]34,[char]39) } } }; if ($url -match '://bgutil-provider:') { $url=$url -replace '://bgutil-provider:', '://127.0.0.1:' }; $pingUrl=($url.TrimEnd('/') + '/ping'); $deadline=(Get-Date).AddSeconds(12); while ((Get-Date) -lt $deadline) { try { $r=Invoke-WebRequest -Uri $pingUrl -UseBasicParsing -TimeoutSec 2; if ($r.StatusCode -eq 200) { Write-Host 'PoToken Provider ready.'; exit 0 } } catch {}; Start-Sleep -Seconds 1 }; Write-Host 'PoToken Provider not ready yet, continuing anyway...'; exit 0"
goto :BOT_WAIT_LAVALINK

:BOT_SKIP_POT
echo [1/3] Skipping PoToken wait for !BOT_LABEL!.

:BOT_WAIT_LAVALINK
if not "!LL_ON!"=="1" goto :BOT_RUN_LOOP
echo [2/3] Waiting for Lavalink...
powershell -NoProfile -Command "$uri='http://127.0.0.1:2333'; $pw='youshallnotpass'; $envFile=if ($env:BOT_ENV_FILE -and (Test-Path $env:BOT_ENV_FILE)) { $env:BOT_ENV_FILE } elseif (Test-Path '.env') { '.env' } else { '' }; if ($envFile) { foreach ($line in Get-Content $envFile) { if ($line -match '^\s*LAVALINK_URI\s*=\s*([^#\r\n]+)') { $uri=$Matches[1].Trim().Trim([char]34,[char]39) } elseif ($line -match '^\s*LAVALINK_PASSWORD\s*=\s*([^#\r\n]+)') { $pw=$Matches[1].Trim().Trim([char]34,[char]39) } } }; if ($uri -match '://lavalink:') { $uri=$uri -replace '://lavalink:', '://127.0.0.1:' }; $verUrl=($uri.TrimEnd('/') + '/version'); $deadline=(Get-Date).AddSeconds(45); while ((Get-Date) -lt $deadline) { try { $r=Invoke-WebRequest -Uri $verUrl -Headers @{Authorization=$pw} -UseBasicParsing -TimeoutSec 2; if ($r.StatusCode -eq 200) { Write-Host ('Lavalink ready: ' + $r.Content); exit 0 } } catch {}; Start-Sleep -Seconds 1 }; Write-Host 'Lavalink startup timed out, continuing anyway...'; exit 0"

:BOT_RUN_LOOP
for /f %%T in ('powershell -NoProfile -Command "[DateTimeOffset]::UtcNow.ToUnixTimeSeconds()"') do set "BOT_T0=%%T"
echo [3/3] Starting !BOT_LABEL!...
python -u bot/main.py
set "BOT_RC=!errorlevel!"
if "!BOT_RC!"=="0" exit /b 0
if "!BOT_RC!"=="-1073741510" exit /b 0
if "!BOT_RC!"=="3221225786" exit /b 0
for /f %%T in ('powershell -NoProfile -Command "[DateTimeOffset]::UtcNow.ToUnixTimeSeconds()"') do set /a "BOT_UPTIME=%%T - !BOT_T0!"
if "!BOT_RC!"=="42" (
    set "BOT_CRASH_STREAK=0"
    if !BOT_UPTIME! geq 20 set "BOT_HOT_STREAK=0"
    set /a "BOT_HOT_STREAK+=1"
    if !BOT_HOT_STREAK! geq 5 (
        echo [Hot Restart] Too many rapid hot restarts ^(!BOT_HOT_STREAK!^); pausing for safety.
        pause
        exit /b 42
    )
    echo [Hot Restart] Respawning !BOT_LABEL! immediately...
    timeout /t 1 /nobreak >nul
    goto :BOT_RUN_LOOP
)
set "BOT_HOT_STREAK=0"
if !BOT_UPTIME! geq 60 set "BOT_CRASH_STREAK=0"
set /a "BOT_CRASH_STREAK+=1"
if !BOT_CRASH_STREAK! geq 5 (
    echo [Crash Guard] !BOT_LABEL! crashed !BOT_CRASH_STREAK! times rapidly; stopping loop.
    pause
    exit /b !BOT_RC!
)
set "BOT_WAIT=3"
if !BOT_CRASH_STREAK! equ 2 set "BOT_WAIT=10"
if !BOT_CRASH_STREAK! equ 3 set "BOT_WAIT=30"
if !BOT_CRASH_STREAK! geq 4 set "BOT_WAIT=60"
echo [Crash Guard] !BOT_LABEL! exited with code !BOT_RC!; restarting in !BOT_WAIT!s...
timeout /t !BOT_WAIT! /nobreak >nul
goto :BOT_WAIT_LAVALINK
