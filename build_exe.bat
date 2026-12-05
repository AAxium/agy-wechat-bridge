@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ==================================================
echo   Agy WeChat Bridge - PyInstaller 一键打包
echo ==================================================

set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
echo [INFO] Using Python: %PY%

"%PY%" -m pip install --upgrade pyinstaller
if errorlevel 1 goto :fail

"%PY%" -m pip show wcferry >nul 2>&1
if errorlevel 1 (
    echo [WARN] 未检测到 wcferry，打包产物将只能使用 Mock 模式。
    set "WCF_OPT="
) else (
    set "WCF_OPT=--collect-all wcferry"
)

echo [INFO] Building AgyWeChatBridge.exe ...
"%PY%" -m PyInstaller --noconfirm --clean --windowed ^
    --name AgyWeChatBridge ^
    --add-data "ui\styles.qss;ui" ^
    --add-data "config.example.json;." ^
    --hidden-import bridge.main ^
    --collect-submodules uvicorn ^
    %WCF_OPT% ^
    app.py
if errorlevel 1 goto :fail

copy /Y "config.example.json" "dist\AgyWeChatBridge\config.example.json" >nul
if exist "config.json" copy /Y "config.json" "dist\AgyWeChatBridge\config.json" >nul

echo.
echo [OK] 打包完成: dist\AgyWeChatBridge\AgyWeChatBridge.exe
echo [TIP] 将整个 dist\AgyWeChatBridge 目录复制到目标电脑即可运行。
echo [TIP] Agy Connector 仍需通过 Python 由 Antigravity MCP 启动（见 README）。
pause
endlocal
exit /b 0

:fail
echo.
echo [ERROR] 打包失败，请检查上方输出。
pause
endlocal
exit /b 1
