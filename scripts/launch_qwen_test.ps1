# Qwen real model calls with fictional DOCX only. ASCII for PowerShell 5.1.
param(
    [string]$DataRoot = (Join-Path $env:LOCALAPPDATA "BRflow\qwen-fictional-test"),
    [string]$IdentitiesFile = "",
    [string]$Actor = "alice",
    [int]$Port = 8767,
    [string]$PythonExe = ""
)
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "qwen_credentials.ps1")
$repo = Split-Path -Parent $PSScriptRoot
if (-not $IdentitiesFile) { $IdentitiesFile = Join-Path $repo "config\identities.json" }
if (-not (Test-Path -LiteralPath $IdentitiesFile -PathType Leaf)) {
    throw "Controlled identities file required. Specify -IdentitiesFile."
}
$IdentitiesFile = (Resolve-Path -LiteralPath $IdentitiesFile).Path
$DataRoot = [System.IO.Path]::GetFullPath($DataRoot)
if (-not $PythonExe) {
    $runtimeRoot = Join-Path $env:LOCALAPPDATA "Python"
    if (Test-Path -LiteralPath $runtimeRoot) {
        $PythonExe = Get-ChildItem -LiteralPath $runtimeRoot -Directory |
            ForEach-Object { Join-Path $_.FullName "python.exe" } |
            Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } |
            Select-Object -First 1
    }
    if (-not $PythonExe) { $PythonExe = "python" }
}
if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) {
    throw "Port $Port is occupied. Existing services are left running. Select -Port."
}
$changes = @{
    BRFLOW_DATA_ROOT = $DataRoot
    BRFLOW_DB_URL = $null
    BRFLOW_ASSETS_DIR = $null
    BRFLOW_EXPORTS_DIR = $null
    BRFLOW_LOG_DIR = $null
    BRFLOW_IDENTITIES_FILE = $IdentitiesFile
    BRFLOW_ALLOW_REAL_LOCAL_TEST = "false"
    BRFLOW_MODEL_MODE = "qwen"
    BRFLOW_QWEN_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    BRFLOW_QWEN_TEXT_MODEL = "qwen3.8-max-0902"
    BRFLOW_QWEN_VISION_MODEL = "qwen3.8-max-0902"
    BRFLOW_WEB_HOST = "127.0.0.1"
    BRFLOW_WEB_PORT = [string]$Port
    BRFLOW_WEB_ACTOR = $Actor
}
$changes["BRFLOW_QWEN_API_KEY"] = Read-BrflowQwenKey -Candidate $env:BRFLOW_QWEN_API_KEY
$previous = @{}
$previousDirectory = Get-Location
try {
    Set-Location -LiteralPath $repo
    foreach ($name in $changes.Keys) {
        $previous[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
        [Environment]::SetEnvironmentVariable($name, $changes[$name], "Process")
    }
    & $PythonExe -m brflow init
    if ($LASTEXITCODE -ne 0) { throw "Initialization failed. Existing data was not deleted." }
    $probeOutput = Join-Path $DataRoot "qwen-probe.json"
    while ($true) {
        Write-Host "Testing synthetic text and generated PNG only. No uploaded files are used."
        & $PythonExe -m brflow model-probe --output $probeOutput
        if ($LASTEXITCODE -eq 0) { break }
        Write-Host "Probe failed. Sanitized details: $probeOutput"
        Write-Host "The API Key remains in this process only while this window is waiting."
        $probeChoice = Read-Host "Enter K to re-enter the Key, R to retry the same Key; any other input exits"
        if ($probeChoice -eq "K") {
            $env:BRFLOW_QWEN_API_KEY = Read-BrflowQwenKey
            $changes["BRFLOW_QWEN_API_KEY"] = $env:BRFLOW_QWEN_API_KEY
        } elseif ($probeChoice -ne "R") { return }
    }
    Write-Host "QWEN REAL MODEL TEST: http://127.0.0.1:$Port/"
    Write-Host "Upload FICTIONAL DOCX, then click the processing button for that upload."
    Write-Host "Built-in demo never calls Qwen. Original business data remains blocked."
    Write-Host "Persistent data: $DataRoot"
    & $PythonExe -m brflow.web
    if ($LASTEXITCODE -ne 0) { throw "Qwen workbench stopped with an error." }
} finally {
    foreach ($name in $previous.Keys) {
        [Environment]::SetEnvironmentVariable($name, $previous[$name], "Process")
    }
    $changes.Remove("BRFLOW_QWEN_API_KEY")
    Set-Location -LiteralPath $previousDirectory.Path
}
