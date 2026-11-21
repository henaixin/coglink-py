@echo off
REM Start coglink-edge in the foreground. Enrolls first if this host has no device.json.
setlocal
cd /d "%~dp0"
if "%COGLINK__AGENT__STATE_DIR%"=="" set COGLINK__AGENT__STATE_DIR=%CD%\state
if "%COGLINK__LOGGING__DIR%"=="" set COGLINK__LOGGING__DIR=%CD%\logs
if not exist "%COGLINK__AGENT__STATE_DIR%" mkdir "%COGLINK__AGENT__STATE_DIR%"
if not exist "%COGLINK__LOGGING__DIR%" mkdir "%COGLINK__LOGGING__DIR%"
if exist "certs\coglink-center-ca.crt" (
  certutil -user -addstore -f Root "certs\coglink-center-ca.crt" >nul 2>nul
)
if not exist "%COGLINK__AGENT__STATE_DIR%\device.json" (
  echo [start] no device.json, enrolling...
  bin\coglink-edge.exe enroll
  if errorlevel 1 (
    echo.
    echo [start] enroll failed. If the center uses a self-signed cert, either
    echo         install that CA into "Trusted Root Certification Authorities",
    echo         or set center.tls_verify: false in the edge config and rebuild.
    pause
    exit /b 1
  )
)
bin\coglink-edge.exe run %*
pause
