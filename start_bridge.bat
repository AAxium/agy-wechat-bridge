@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion

cd /d "%~dp0"

echo ==================================================
echo   Antigravity WeChat Bridge (:8080)
echo ==================================================

if not exist "config.json" (
    echo [INFO] config.json not found, copying from config.example.json...
    copy /Y "config.example.json" "config.json" >nul
)

set "PYTHON_EXE=python"
if exist ".venv\Scripts\python.exe" (
    set "PYTHON_EXE=.venv\Scripts\python.exe"
)

echo [INFO] Using Python: %PYTHON_EXE%
echo [INFO] Starting WeChat Bridge service...
echo [TIP]  Set WECHAT_MOCK_MODE=1 to test without WeChat PC client.
echo.

"%PYTHON_EXE%" -m bridge.main

if errorlevel 1 (
    echo.
    echo [ERROR] Bridge exited with error code %errorlevel%.
    pause
)
endlocal
