@echo off
setlocal
cd /d "%~dp0"
"python\python.exe" -IB collector_entry.py stop
if errorlevel 1 pause
