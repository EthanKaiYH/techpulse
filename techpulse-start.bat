@echo off
setlocal EnableExtensions

rem ============================================================
rem  TechPulse 快速启动（CMD 版，独立脚本）
rem  用法:
rem    techpulse-start.bat              启动 API + 前端（真实联调库 var\techpulse-smoke.db）
rem    techpulse-start.bat -sample       样例库 var\techpulse-demo.db（缺失时自动建库 + seed-demo）
rem    techpulse-start.bat -collect      启动前先真实采集一轮（run-once --smoke，仅真实库）
rem  两个最小化窗口运行：techpulse-api / techpulse-frontend
rem  停止: techpulse-stop.bat    状态: techpulse-status.bat
rem ============================================================

set "ROOT=%~dp0"
set "RUNDIR=%ROOT%var\run"
set "VENV_PY=%ROOT%.venv\Scripts\python.exe"
set "API_EXE=%RUNDIR%\techpulse-api.exe"
set "API_PORT=8091"
set "WEB_PORT=5173"
set "API_URL=http://127.0.0.1:%API_PORT%"

if not exist "%VENV_PY%" (
    echo [错误] 未找到 %VENV_PY%
    echo 先按 README 创建环境: python -m venv .venv ^&^& .\.venv\Scripts\python.exe -m pip install -e '.\collector[dev]'
    exit /b 1
)
if not exist "%RUNDIR%" mkdir "%RUNDIR%"

set "SAMPLE="
set "COLLECT="
if /i "%~1"=="-sample"  set "SAMPLE=1"
if /i "%~1"=="-collect" set "COLLECT=1"
if /i "%~2"=="-sample"  set "SAMPLE=1"
if /i "%~2"=="-collect" set "COLLECT=1"

if defined SAMPLE (
    set "DB=%ROOT%var\techpulse-demo.db"
    set "DATASET=sample"
) else (
    set "DB=%ROOT%var\techpulse-smoke.db"
    set "DATASET=live"
)
set "TECHPULSE_DB_PATH=%DB%"

if exist "%DB%" (
    echo 数据库: %DB% [已存在]
) else (
    echo 初始化数据库 ^(dataset=%DATASET%^)...
    "%VENV_PY%" -m techpulse_collector init-db --dataset %DATASET%
    if errorlevel 1 exit /b 1
    if /i "%DATASET%"=="sample" (
        "%VENV_PY%" -m techpulse_collector seed-demo
        if errorlevel 1 exit /b 1
    )
)

if defined COLLECT (
    if /i "%DATASET%"=="sample" (
        echo [提示] 样例库为固定示例数据，忽略 -collect
    ) else (
        echo 执行真实采集 ^(run-once --smoke^)...
        "%VENV_PY%" -m techpulse_collector run-once --smoke
    )
)

call :port_listen %API_PORT%
if defined LISTEN (
    echo 端口 %API_PORT% 已有服务监听，跳过 API 启动（如需切换数据库先 techpulse-stop.bat）
    goto start_web
)
echo 构建 Go API ...
go -C "%ROOT%server" build -o "%API_EXE%" ./cmd/api
if errorlevel 1 (
    echo [错误] go build 失败
    exit /b 1
)
start "techpulse-api" /min "%API_EXE%"
set /a TRIES=0
:wait_api
ping -n 2 127.0.0.1 >nul
curl -s -f -m 2 -o NUL "%API_URL%/healthz" >nul 2>&1
if not errorlevel 1 (
    echo API 已就绪: %API_URL%
    goto start_web
)
set /a TRIES+=1
if %TRIES% lss 30 goto wait_api
echo [警告] API 未在预期时间内就绪，请查看 techpulse-api 窗口
goto start_web

:start_web
if not exist "%ROOT%frontend\node_modules" (
    echo [提示] frontend\node_modules 不存在，先执行: npm --prefix frontend ci
    goto done_start
)
call :port_listen %WEB_PORT%
if defined LISTEN (
    echo 端口 %WEB_PORT% 已有前端监听，跳过启动
    goto done_start
)
start "techpulse-frontend" /min /D "%ROOT%frontend" cmd /c "npm run dev"
set /a TRIES=0
:wait_web
ping -n 2 127.0.0.1 >nul
call :port_listen %WEB_PORT%
if defined LISTEN (
    echo 前端已就绪: http://localhost:%WEB_PORT%
    goto done_start
)
set /a TRIES+=1
if %TRIES% lss 30 goto wait_web
echo [警告] 前端未在预期时间内就绪，请查看 techpulse-frontend 窗口

:done_start
echo.
echo 看板: http://localhost:5173/    停止: techpulse-stop.bat
exit /b 0

:port_listen
rem %1=端口；结果: LISTEN=1（有监听）/ 未定义（无）
set "LISTEN="
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:":%1 .*LISTENING"') do (
    set "LISTEN=1"
)
exit /b 0
