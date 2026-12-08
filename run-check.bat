@echo off
cd /d "%~dp0"
py -m x32check check
if errorlevel 1 pause
