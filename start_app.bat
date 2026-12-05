@echo off
rem Agy WeChat Bridge Desktop - 无控制台黑框一键启动（pythonw.exe）
cd /d "%~dp0"

if not exist "config.json" (
    copy /Y "config.example.json" "config.json" >nul
)

set "PYW=pythonw"
if exist ".venv\Scripts\pythonw.exe" set "PYW=%~dp0.venv\Scripts\pythonw.exe"

start "" "%PYW%" "%~dp0app.py" %*
exit /b 0
