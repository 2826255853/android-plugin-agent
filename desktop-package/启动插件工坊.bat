@echo off
setlocal
cd /d "%~dp0"
if not exist "%~dp0runtime\pythonw.exe" (
    echo 运行环境缺失，请重新解压完整软件包。
    pause
    exit /b 1
)
start "" "%~dp0runtime\pythonw.exe" "%~dp0scripts\desktop_console.py"
endlocal
