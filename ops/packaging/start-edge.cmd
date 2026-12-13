@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1

set "edge_token=__EDGE_ENROLL_TOKEN__"
findstr /r /c:"^[ ]*edge_token: *[^ #]" edge.yaml >nul 2>&1 || goto missing_token
findstr /r /c:"^[ ]*edge_token:.*%edge_token%" edge.yaml >nul 2>&1 && goto missing_token

set "edge_exe=coglink-edge.exe"
if exist "coglink-edge-console.exe" set "edge_exe=coglink-edge-console.exe"
if not exist "%edge_exe%" exit /b 1
if not exist logs mkdir logs
if not exist logs exit /b 1
if not exist .tmp mkdir .tmp
if not exist .tmp exit /b 1
set "TEMP=%CD%\.tmp"
set "TMP=%TEMP%"
start "" /b "%edge_exe%" run --config .\edge.yaml --no-gui --enroll-if-needed <nul >>logs\edge.log 2>&1 || exit /b 1
exit /b 0

:missing_token
>&2 echo 请补全 edge 注册令牌（edge.yaml 的 tokens.edge_token）
exit /b 1
