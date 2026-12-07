@echo off
setlocal
chcp 65001 >nul
set PYTHONUTF8=1
title TA_USDT Paper Trading (http://127.0.0.1:8788)
cd /d "%~dp0.."

set "PY_EXE=C:\Users\gzmes\AppData\Local\Programs\Python\Python311\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"

set "ARGS=%*"
if "%ARGS%"=="" set "ARGS=--daemon"

echo ====================================================
echo   TA_USDT Paper Trading Engine Starting...
echo   Dashboard : http://127.0.0.1:8788
echo   Data Dir  : %CD%\paper_trading\data
echo   Press Ctrl+C to stop safely
echo ====================================================
"%PY_EXE%" -u -m paper_trading.engine %ARGS%
echo.
echo Paper trading stopped (exit code %ERRORLEVEL%).
if "%*"=="" pause
