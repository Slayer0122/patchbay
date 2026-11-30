@echo off
rem Patchbay launcher - starts the desktop shell without a console window
cd /d "%~dp0"
rem Fork/merge switch: default ON. To force OFF, set PB_FORK=0 before launch (E5 regression).
if not defined PB_FORK set "PB_FORK=1"
set "PY=%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
if not exist "%PY%" set "PY=pythonw"
start "" "%PY%" "%~dp0app.py"
