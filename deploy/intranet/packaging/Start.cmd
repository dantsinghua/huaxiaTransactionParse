@echo off
setlocal
cd /d "%~dp0"
"python\python.exe" -IB collector_entry.py start
if not errorlevel 1 exit /b 0
echo Start failed. Check collector.env and the current user permissions.
pause
exit /b 1
