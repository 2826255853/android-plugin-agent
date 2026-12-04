@echo off
where pythonw.exe >nul 2>nul
if errorlevel 1 (
    echo Python with Tk is required. Install Python and add it to PATH.
    pause
    exit /b 1
)
start "" pythonw.exe "%~dp0scripts\desktop_console.py"
