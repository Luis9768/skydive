@echo off
title Jarvis Painel
cd /d "%~dp0"
.\.venv\Scripts\python.exe -m src.dashboard
pause
