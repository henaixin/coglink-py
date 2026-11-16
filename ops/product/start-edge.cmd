@echo off
setlocal
cd /d "%~dp0"
title CogLink Edge
echo ============================================
echo  CogLink Edge - starting
echo ============================================
echo.
echo [1/2] Registering this device ...
bin\coglink-edge.exe enroll --config edge.yaml
if errorlevel 1 (
  echo.
  echo Registration FAILED. Send the message above back.
  pause
  exit /b 1
)
echo.
echo [2/2] Running. KEEP THIS WINDOW OPEN.
echo Device code is shown above. Center: https://8.160.112.188:10083
echo.
bin\coglink-edge.exe run --config edge.yaml
echo.
echo Edge stopped. Press any key to close.
pause
