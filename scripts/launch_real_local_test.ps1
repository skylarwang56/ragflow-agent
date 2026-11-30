# Authorized real DOCX, local processing only. ASCII for PowerShell 5.1.
param(
    [string]$DataRoot = (Join-Path $env:LOCALAPPDATA "BRflow\real-local-test"),
    [string]$IdentitiesFile = "",
    [string]$Actor = "alice",
    [int]$Port = 8766,
    [string]$PythonExe = ""
)
$ErrorActionPreference = "Stop"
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
    throw "Port $Port is already in use. Select a different -Port."
}
$changes = @{
    BRFLOW_DATA_ROOT = $DataRoot
    BRFLOW_DB_URL = $null
    BRFLOW_ASSETS_DIR = $null
    BRFLOW_EXPORTS_DIR = $null
    BRFLOW_LOG_DIR = $null
    BRFLOW_IDENTITIES_FILE = $IdentitiesFile
    BRFLOW_ALLOW_REAL_LOCAL_TEST = "true"
    BRFLOW_MODEL_MODE = "rules"
    BRFLOW_WEB_HOST = "127.0.0.1"
    BRFLOW_WEB_PORT = [string]$Port
    BRFLOW_WEB_ACTOR = $Actor
}
$previous = @{}
$previousDirectory = Get-Location
try {
    Set-Location -LiteralPath $repo
    foreach ($name in $changes.Keys) {
        $previous[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
        [Environment]::SetEnvironmentVariable($name, $changes[$name], "Process")
    }
    & $PythonExe -m brflow init
    if ($LASTEXITCODE -ne 0) { throw "Initialization failed; no existing data was deleted." }
    Write-Host "Authorized real DOCX test: http://127.0.0.1:$Port/"
    Write-Host "Persistent data: $DataRoot"
    Write-Host "Choose authorized real data in the upload form. Vision remains simulated."
    Write-Host "Local rules only. Stop with Ctrl+C. No automatic asset expiration."
    & $PythonExe -m brflow.web
    if ($LASTEXITCODE -ne 0) { throw "Workbench stopped with an error." }
} finally {
    foreach ($name in $previous.Keys) {
        [Environment]::SetEnvironmentVariable($name, $previous[$name], "Process")
    }
    Set-Location -LiteralPath $previousDirectory.Path
}
