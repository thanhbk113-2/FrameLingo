@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Mo http://127.0.0.1:8765 trong trinh duyet (tu dong mo). Dong cua so nay de dung chuong trinh.
python server.py
pause
