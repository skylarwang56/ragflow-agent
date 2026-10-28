@echo off
chcp 65001 >nul
title Better Rag flow 工作台
setlocal enabledelayedexpansion
cd /d "%~dp0.."

echo ============================================
echo   Better Rag flow 工作台（本机使用）
echo   地址：http://127.0.0.1:8765
echo   停止方式：关闭"BRflow服务"窗口，或按 Ctrl+C
echo ============================================

rem ---- 1) Python 检查 ----
where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 未找到 python。请先安装 Python 3.12+ 并加入 PATH 后重试。
  echo        首次安装本工具：pip install -e .（在本目录执行）
  pause
  exit /b 1
)

python -c "import brflow" >nul 2>nul
if errorlevel 1 (
  echo [提示] 未检测到 brflow，尝试安装：python -m pip install -e .
  python -m pip install -e .
  if errorlevel 1 (
    echo [错误] 安装失败。请检查网络或手动执行：python -m pip install -e .
    pause
    exit /b 1
  )
)

rem ---- 2) 端口占用检查（已运行则直接打开页面） ----
netstat -ano 2>nul | findstr ":8765" | findstr "LISTENING" >nul
if not errorlevel 1 (
  echo [提示] 端口 8765 已在监听——工作台可能已在运行，直接打开页面。
  start "" http://127.0.0.1:8765/
  pause
  exit /b 0
)

rem ---- 3) 启动服务（独立最小化窗口，日志落 %LOCALAPPDATA%） ----
set "SRVLOG=%LOCALAPPDATA%\BRflow工作台服务日志.txt"
start "BRflow服务" /min cmd /c "python -m brflow.web > "%SRVLOG%" 2>&1"

rem ---- 4) 轮询健康检查（最多约 30 秒），成功后打开浏览器 ----
set /a tries=0
:wait_health
timeout /t 1 /nobreak >nul
powershell -NoProfile -Command "try{Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8765/api/health -TimeoutSec 2|Out-Null;exit 0}catch{exit 1}" >nul 2>nul
if not errorlevel 1 goto started
set /a tries+=1
if !tries! lss 30 goto wait_health
echo [错误] 服务未能在 30 秒内就绪。请查看日志：%SRVLOG%
echo        常见原因：库未初始化（先运行 brflow init）、身份配置缺失、端口被占用。
pause
exit /b 1

:started
echo [完成] 工作台已就绪，正在打开浏览器…
start "" http://127.0.0.1:8765/
echo 本窗口可关闭；停止服务请关闭标题为"BRflow服务"的窗口。
pause
exit /b 0
