@echo off
setlocal
cd /d "%~dp0"
"python\python.exe" -IB collector_entry.py status
pause
