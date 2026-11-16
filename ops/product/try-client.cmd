@echo off
setlocal
cd /d "%~dp0"
title CogLink Client - self check
set "HOME=%CD%\home"
if not exist "%HOME%\.config\coglink" mkdir "%HOME%\.config\coglink"
copy /y client.yaml "%HOME%\.config\coglink\client.yaml" >nul
echo ============================================
echo  CogLink Client - doctor
echo ============================================
bin\coglink-client.exe doctor
echo.
echo Exit code: %errorlevel%
echo.
pause
