@echo off
rem 启动 WorkBuddy 并打开 CDP 调试端口（默认 9223）
rem 路径优先取环境变量 PB_WORKBUDDY_EXE，其次常见安装位置；
rem 也可以不跑本脚本，直接在 patchbay.local.json 里配置 workbuddy_exe，由 Patchbay 自动拉起。
set "EXE=%PB_WORKBUDDY_EXE%"
if not defined EXE set "EXE=%LOCALAPPDATA%\Programs\WorkBuddy\WorkBuddy.exe"
if not defined EXE set "EXE=%ProgramFiles%\WorkBuddy\WorkBuddy.exe"
if not exist "%EXE%" (
  echo 没找到 WorkBuddy：请设置环境变量 PB_WORKBUDDY_EXE 指向 WorkBuddy.exe
  exit /b 1
)
set "PORT=%PB_WORKBUDDY_CDP_PORT%"
if not defined PORT set "PORT=9223"
taskkill /IM WorkBuddy.exe /F >nul 2>&1
timeout /t 2 >nul
start "" "%EXE%" --remote-debugging-port=%PORT%
