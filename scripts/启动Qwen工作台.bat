@echo off
rem Qwen launcher. Keep batch body ASCII-only for Windows cmd.
setlocal
cd /d "%~dp0.."
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch_qwen_test.ps1"
set "brflow_exit_code=%ERRORLEVEL%"
if not "%brflow_exit_code%"=="0" pause
endlocal & exit /b %brflow_exit_code%
