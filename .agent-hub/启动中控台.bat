@echo off
chcp 65001 >nul
cd /d "%~dp0.."
echo 正在启动 Agent Hub 多智能体中控台 (http://127.0.0.1:8200) ...
start "" "http://127.0.0.1:8200"
python .agent-hub/bin/ui_server.py --port 8200
pause
