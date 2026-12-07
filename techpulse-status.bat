@echo off
setlocal EnableExtensions

rem ============================================================
rem  TechPulse 状态查看（CMD 版，独立脚本）
rem  用法: techpulse-status.bat
rem  启动: techpulse-start.bat    停止: techpulse-stop.bat
rem ============================================================

set "ROOT=%~dp0"
set "API_PORT=8091"
set "WEB_PORT=5173"
set "API_URL=http://127.0.0.1:%API_PORT%"

if exist "%ROOT%var\techpulse-smoke.db" (echo 真实库: var\techpulse-smoke.db [存在]) else (echo 真实库: var\techpulse-smoke.db [缺失])
if exist "%ROOT%var\techpulse-demo.db" (echo 样例库: var\techpulse-demo.db [存在]) else (echo 样例库: var\techpulse-demo.db [缺失])
call :port_listen %API_PORT%
if defined LISTEN (
    echo API  端口: %API_PORT% 监听中
    curl -s -m 3 "%API_URL%/healthz"
    echo.
) else (
    echo API  端口: %API_PORT% 未监听
)
call :port_listen %WEB_PORT%
if defined LISTEN (
    echo 前端端口: %WEB_PORT% 监听中
) else (
    echo 前端端口: %WEB_PORT% 未监听
)
echo.
echo 看板: http://localhost:5173/    API: %API_URL%/healthz
exit /b 0

:port_listen
rem %1=端口；结果: LISTEN=1（有监听）/ 未定义（无）
set "LISTEN="
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:":%1 .*LISTENING"') do (
    set "LISTEN=1"
)
exit /b 0
