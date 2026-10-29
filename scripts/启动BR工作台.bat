@echo off
rem Better Rag flow workbench launcher (thin wrapper; logic in PowerShell
rem because cmd mis-parses UTF-8 Chinese batch bodies after mid-file chcp,
rem verified 2026-10-28). Keep this file ASCII-only.
setlocal
cd /d "%~dp0.."
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch_workbench.ps1"
endlocal
