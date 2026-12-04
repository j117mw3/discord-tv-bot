@echo off
title TV Bot

:: ── Optional: pin to a specific Python if you have multiple installs ─────
:: set PYTHON=C:\Python311\python.exe
set PYTHON=python

:: ─────────────────────────────────────────────────────────────────────────

cd /d "%~dp0"

echo [TV Bot] Starting...
echo.

%PYTHON% tv_bot.py

echo.
echo [TV Bot] Process exited. Press any key to close.
pause >nul
