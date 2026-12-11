@echo off
setlocal
set "CONSOLE_ENV=%~dp0.venv-desktop-console"
set "CONSOLE_PYTHON=%CONSOLE_ENV%\Scripts\python.exe"
set "CONSOLE_PYTHONW=%CONSOLE_ENV%\Scripts\pythonw.exe"

if not exist "%CONSOLE_PYTHONW%" goto create_environment
"%CONSOLE_PYTHON%" -I -c "import pip, sys, tkinter; sys.exit(sys.version_info[:2] != (3, 12))" >nul 2>nul
if not errorlevel 1 goto install_dependencies

:create_environment
py -3.12 -I -c "import sys, sysconfig, tkinter; sys.exit(sysconfig.get_platform() != 'win-amd64')"
if errorlevel 1 goto missing_python
echo Creating the desktop console Python environment...
py -3.12 -I -m venv "%CONSOLE_ENV%"
if errorlevel 1 goto setup_failed

:install_dependencies
"%CONSOLE_PYTHON%" -I -m pip install --quiet --disable-pip-version-check --only-binary=:all: -r "%~dp0scripts\requirements-desktop-console.txt"
if errorlevel 1 goto setup_failed
start "" "%CONSOLE_PYTHONW%" -E -s "%~dp0scripts\desktop_console.py"
if errorlevel 1 goto setup_failed
exit /b 0

:missing_python
echo Install Windows x64 Python 3.12 with Tcl/Tk and the Python launcher ^(py.exe^), then try again.
pause
exit /b 1

:setup_failed
echo Desktop console setup failed. Review the error above and run this launcher again.
pause
exit /b 1
