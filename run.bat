@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo .venv not found. See README.md for setup commands.
    pause
    exit /b 1
)

".venv\Scripts\python.exe" bot.py
pause
