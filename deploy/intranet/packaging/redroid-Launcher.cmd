@echo off
setlocal
cd /d "%~dp0"
if defined HX_WSL_DISTRO goto selected
wsl.exe -- sh -s -- "%~dp0." "%~1" < "%~dp0wsl-launch.sh"
exit /b %errorlevel%
:selected
wsl.exe -d "%HX_WSL_DISTRO%" -- sh -s -- "%~dp0." "%~1" < "%~dp0wsl-launch.sh"
exit /b %errorlevel%
