@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
cd /d "%~dp0"

where node >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Node.js not found in PATH. Cannot start PoToken provider.
    pause
    exit /b 1
)

if not exist "%~dp0bgutil\server\build\main.js" (
    echo [PoToken] First-time setup: cloning and building bgutil-ytdlp-pot-provider...
    if not exist "%~dp0bgutil" (
        git clone --depth 1 --branch 2.0.2 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git "%~dp0bgutil"
        if !errorlevel! neq 0 (
            echo [PoToken] Tag 2.0.2 clone failed, cloning default branch...
            git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git "%~dp0bgutil"
        )
    )
    if exist "%~dp0bgutil\server\package.json" (
        pushd "%~dp0bgutil\server"
        call npm.cmd ci
        call npx.cmd tsc
        popd
    )
)

if not exist "%~dp0bgutil\server\build\main.js" (
    echo [ERROR] PoToken server entrypoint not found: %~dp0bgutil\server\build\main.js
    pause
    exit /b 1
)

echo Starting BaoGe PoToken Provider on http://127.0.0.1:4416 ...
node "%~dp0bgutil\server\build\main.js" --host 127.0.0.1 --port 4416
