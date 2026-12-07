@echo off
setlocal EnableExtensions

rem ============================================================
rem  TechPulse 入口调度（CMD 版）
rem  实际逻辑在三个独立脚本中，本文件只做转发：
rem    techpulse.bat start             启动 API + 前端（真实联调库 var\techpulse-smoke.db）
rem    techpulse.bat start -sample      样例库 var\techpulse-demo.db（缺失时自动建库 + seed-demo）
rem    techpulse.bat start -collect     启动前先真实采集一轮（run-once --smoke，仅真实库）
rem    techpulse.bat stop               停止 API 与前端
rem    techpulse.bat status             查看状态（默认动作）
rem  也可直接双击 / 调用子脚本：
rem    techpulse-start.bat [-sample] [-collect]
rem    techpulse-stop.bat
rem    techpulse-status.bat
rem ============================================================

set "ACTION=%~1"
if "%ACTION%"=="" set "ACTION=status"

if /i "%ACTION%"=="start"  call "%~dp0techpulse-start.bat" %~2 %~3 & exit /b
if /i "%ACTION%"=="stop"   call "%~dp0techpulse-stop.bat" & exit /b
if /i "%ACTION%"=="status" call "%~dp0techpulse-status.bat" & exit /b

echo 用法: techpulse.bat [start [-sample] [-collect] ^| stop ^| status]
exit /b 2
