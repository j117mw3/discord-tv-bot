@echo off
title TV Bot

:: MUST be python version 3.9 or Higher!
:: ── Optional: pin to a specific Python if you have multiple installs ─────
:: set PYTHON=C:\Python311\python.exe
set PYTHON=py -3.11
:: ─────────────────────────────────────────────────────────────────────────

cd /d "%~dp0"

:: Required environment variables (set them outside this file so secrets are not shared):
::   TV_BOT_TOKEN  - Discord bot token
::   TV_CHANNEL_ID - Numeric Discord channel ID for the control panel
:: Optional: TV_SHOWS_PATH, TV_GUILD_ID, THEINTRODB_API_KEY

echo [TV Bot] Starting...
echo.

%PYTHON% bot.py

echo.
echo [TV Bot] Process exited. Press any key to close.
pause >nul
