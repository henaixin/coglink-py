@echo off
setlocal
cd /d "%~dp0"
title CogLink Edge
echo ============================================
echo  CogLink Edge - starting
echo ============================================
echo.
echo [1/2] Registering this device ...
rem enroll prints the device code and the 6-digit local password. The password
rem is stored in device.json and is asked for by the controlling side.
bin\coglink-edge.exe enroll --config edge.yaml
if errorlevel 1 (
  echo.
  echo Registration FAILED. Send the message above back.
  pause
  exit /b 1
)
echo.
echo [2/2] Running. KEEP THIS WINDOW OPEN.
echo Device code and local password are shown above.
echo Give both to whoever connects to this device. Center: https://center.example.com:10083
echo.
bin\coglink-edge.exe run --config edge.yaml
echo.
echo Edge stopped. Press any key to close.
pause
