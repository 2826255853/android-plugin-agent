@echo off
setlocal
cd /d "%~dp0"
if not exist "%~dp0runtime\python.exe" goto missing_files
if not exist "%~dp0runtime\pythonw.exe" goto missing_files
if not exist "%~dp0desktop_launcher.py" goto missing_files
if not exist "%~dp0scripts\desktop_console.py" goto missing_files
"%~dp0runtime\python.exe" -c "import tkinter, segno"
if errorlevel 1 goto runtime_error
start "" "%~dp0runtime\pythonw.exe" "%~dp0desktop_launcher.py"
exit /b 0

:missing_files
echo Package files are missing. Extract the complete ZIP before starting the app.
pause
exit /b 1

:runtime_error
echo The bundled runtime could not load. Review the error above and extract the ZIP again.
pause
exit /b 1
