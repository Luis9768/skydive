@echo off
title Skydive Painel
cd /d "%~dp0"
.\.venv\Scripts\python.exe -m src.dashboard
pause
