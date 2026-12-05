@echo off
setlocal EnableExtensions DisableDelayedExpansion

pushd "%~dp0android-app" || goto :failed
call ".\gradlew.bat" :app:assembleDebug
if errorlevel 1 (
    popd
    goto :failed
)
set "apkPath=%CD%\app\build\outputs\apk\debug\app-debug.apk"
popd

if not exist "%apkPath%" (
    echo APK not found: "%apkPath%"
    goto :failed
)

echo.
echo APK ready: "%apkPath%"
start "" "%SystemRoot%\explorer.exe" /select,"%apkPath%"
exit /b 0

:failed
echo.
echo APK build failed. See the output above.
pause
exit /b 1
