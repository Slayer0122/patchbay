@echo off
rem 启动 Patchbay 本地 Web UI（已在运行则只打开浏览器）
cd /d "%~dp0"
set "PORT=%PB_PORT%"
if not defined PORT set "PORT=8765"
powershell -NoProfile -Command "try { (New-Object Net.Sockets.TcpClient('127.0.0.1',%PORT%)).Close() } catch { Start-Process python -ArgumentList 'pb_web.py' -WorkingDirectory '%~dp0' -WindowStyle Hidden; Start-Sleep -Seconds 3 }"
start "" http://127.0.0.1:%PORT%
