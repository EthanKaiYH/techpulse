@echo off
setlocal EnableExtensions

rem ============================================================
rem  TechPulse 快速停止（CMD 版，独立脚本）
rem  用法: techpulse-stop.bat
rem  按窗口标题终止 techpulse-api / techpulse-frontend 两个进程树，
rem  再按端口兜底清理（校验进程名，避免误杀无关进程）。
rem  启动: techpulse-start.bat    状态: techpulse-status.bat
rem ============================================================

set "API_PORT=8091"
set "WEB_PORT=5173"

taskkill /FI "WINDOWTITLE eq techpulse-api*" /T /F >nul 2>&1
taskkill /FI "WINDOWTITLE eq techpulse-frontend*" /T /F >nul 2>&1
rem 端口兜底清理（校验进程名，避免误杀无关进程）
call :port_pid %API_PORT% "techpulse"
call :port_pid %WEB_PORT% "node"
echo 完成。
exit /b 0

:port_pid
rem %1=端口 %2=期望进程名子串；有监听且进程名匹配才清理
set "KPID="
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:":%1 .*LISTENING"') do set "KPID=%%p"
if not defined KPID exit /b 0
set "KNAME="
for /f "skip=3 tokens=1" %%n in ('tasklist /FI "PID eq %KPID%" 2^>nul') do if not defined KNAME set "KNAME=%%n"
echo %KNAME% | findstr /i /c:"%2" >nul
if not errorlevel 1 (
    taskkill /T /F /PID %KPID% >nul 2>&1
    echo 按端口清理 %2（pid %KPID%）
) else (
    echo [提示] 端口 %1 被进程 %KNAME%（pid %KPID%）占用，不是 TechPulse 组件，未处理
)
exit /b 0
