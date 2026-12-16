@echo off
REM One-click cleanup of the screenshots produced by the WeChat export.
REM This file is copied next to the data by autoscroll_capture.ps1, so it can be
REM double-clicked from the export folder.
REM
REM All user-facing text and the confirmation prompt live in the .ps1, because
REM cmd.exe mangles UTF-8 Chinese written directly in a .bat body.
REM
REM Usage:
REM   cleanup_screenshots.bat                 (uses the folder it sits in)
REM   cleanup_screenshots.bat "relative\data\root" (explicit data root)

setlocal
set "PS1=%~dp0cleanup_screenshots.ps1"

if not exist "%PS1%" (
    echo [ERROR] cleanup_screenshots.ps1 not found next to this .bat
    pause
    exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%PS1%" %*

echo.
pause
endlocal
