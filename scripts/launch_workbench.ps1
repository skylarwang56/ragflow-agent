# Better Rag flow 工作台启动逻辑（由 启动BR工作台.bat 调用）。
# 说明：Windows PowerShell 5.1 对无 BOM 的 UTF-8 脚本按 ANSI 解析，本文件必须
# 保持 UTF-8 带 BOM 编码（发布/修改时注意，勿去除 BOM）。
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo
$port = 8765
$url = "http://127.0.0.1:$port/"
$srvLog = Join-Path $env:LOCALAPPDATA "BRflow工作台服务日志.txt"

Write-Host "============================================"
Write-Host "  Better Rag flow 工作台（本机使用）"
Write-Host "  地址：$url"
Write-Host "  停止方式：关闭 'BRflow服务' 窗口"
Write-Host "============================================"

# 1) Python 检查
if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
  Write-Host "[错误] 未找到 python。请先安装 Python 3.12+ 并加入 PATH 后重试。"
  Write-Host "       首次安装本工具：pip install -e .（在本目录执行）"
  Read-Host "按回车键退出"
  exit 1
}

# 2) brflow 安装检查（未安装时如实提示并尝试安装）
python -c "import brflow" 2>$null
if ($LASTEXITCODE -ne 0) {
  Write-Host "[提示] 未检测到 brflow，尝试安装：python -m pip install -e ."
  python -m pip install -e .
  if ($LASTEXITCODE -ne 0) {
    Write-Host "[错误] 安装失败。请检查网络后手动执行：python -m pip install -e ."
    Read-Host "按回车键退出"
    exit 1
  }
}

# 3) 端口占用检查（已运行则直接打开页面）
$listening = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
if ($listening) {
  Write-Host "[提示] 端口 $port 已在监听——工作台可能已在运行，直接打开页面。"
  Start-Process $url
  Read-Host "按回车键退出"
  exit 0
}

# 4) 启动服务（独立最小化控制台窗口；关闭该窗口即停止服务）
Start-Process cmd -WindowStyle Minimized -ArgumentList "/c", "title BRflow服务 && python -m brflow.web > `"$srvLog`" 2>&1"

# 5) 轮询健康检查（最多约 30 秒），就绪后打开浏览器
$ready = $false
for ($i = 0; $i -lt 30; $i++) {
  Start-Sleep -Seconds 1
  try {
    Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$port/api/health" -TimeoutSec 2 | Out-Null
    $ready = $true
    break
  } catch { }
}
if (-not $ready) {
  Write-Host "[错误] 服务未能在 30 秒内就绪。请查看日志：$srvLog"
  Write-Host "       常见原因：库未初始化（先运行 brflow init）、身份配置缺失、端口被占用。"
  Read-Host "按回车键退出"
  exit 1
}

Write-Host "[完成] 工作台已就绪，正在打开浏览器…"
Start-Process $url
Read-Host "服务在独立窗口运行；按回车键关闭本窗口（服务不受影响）"
exit 0
