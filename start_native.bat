@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"

set "POT_ON=1"
if exist ".env" (
    for /f "usebackq tokens=1,* delims==" %%A in (".env") do (
        set "K=%%A"
        set "V=%%B"
        if /i "!K!"=="POT_ENABLED" (
            set "V=!V:"=!"
            set "V=!V:'=!"
            if /i "!V!"=="false" set "POT_ON=0"
            if /i "!V!"=="0" set "POT_ON=0"
            if /i "!V!"=="no" set "POT_ON=0"
        )
    )
)

if "!POT_ON!"=="1" (
    where node >nul 2>&1
    if !errorlevel! equ 0 (
        if exist "%~dp0pot-provider\start_pot.bat" (
            echo [1/3] Starting PoToken Provider ^(bgutil^)...
            start "BaoGe PoToken Provider" cmd /k ""%~dp0pot-provider\start_pot.bat""
            echo Waiting for PoToken Provider...
            powershell -NoProfile -Command "$url='http://127.0.0.1:4416'; if (Test-Path '.env') { foreach ($line in Get-Content '.env') { if ($line -match '^\s*POT_PROVIDER_URL\s*=\s*(.+)$') { $url=$Matches[1].Trim().Trim([char]34,[char]39) } } }; if ($url -match '://bgutil-provider:') { $url=$url -replace '://bgutil-provider:', '://127.0.0.1:' }; $pingUrl=($url.TrimEnd('/') + '/ping'); $deadline=(Get-Date).AddSeconds(10); while ((Get-Date) -lt $deadline) { try { $r=Invoke-WebRequest -Uri $pingUrl -UseBasicParsing -TimeoutSec 2; if ($r.StatusCode -eq 200) { Write-Host 'PoToken Provider ready.'; exit 0 } } catch {}; Start-Sleep -Seconds 1 }; Write-Host 'PoToken Provider not ready yet, continuing anyway...'; exit 0"
        ) else (
            echo [1/3] Skipping PoToken Provider ^(pot-provider\start_pot.bat not found^).
        )
    ) else (
        echo [1/3] Skipping PoToken Provider ^(Node.js not found^).
    )
) else (
    echo [1/3] PoToken Provider disabled by POT_ENABLED.
)

echo [2/3] Starting native Lavalink 4.2 server...
start "BaoGe Lavalink 4.2" cmd /k ""%~dp0lavalink\start_lavalink.bat""

echo Waiting for Lavalink...
powershell -NoProfile -Command "$uri='http://127.0.0.1:2333'; $pw='youshallnotpass'; if (Test-Path '.env') { foreach ($line in Get-Content '.env') { if ($line -match '^\s*LAVALINK_URI\s*=\s*(.+)$') { $uri=$Matches[1].Trim().Trim([char]34,[char]39) } elseif ($line -match '^\s*LAVALINK_PASSWORD\s*=\s*(.+)$') { $pw=$Matches[1].Trim().Trim([char]34,[char]39) } } }; $verUrl=($uri.TrimEnd('/') + '/version'); $deadline=(Get-Date).AddSeconds(45); while ((Get-Date) -lt $deadline) { try { $r=Invoke-WebRequest -Uri $verUrl -Headers @{Authorization=$pw} -UseBasicParsing -TimeoutSec 2; if ($r.StatusCode -eq 200) { Write-Host ('Lavalink ready: ' + $r.Content); exit 0 } } catch {}; Start-Sleep -Seconds 1 }; Write-Host 'Lavalink startup timed out, continuing anyway...'; exit 0"

echo [3/3] Starting BaoGe Music Bot...
python -u bot/main.py
