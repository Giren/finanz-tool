@echo off
cd /d "%~dp0"
if not exist venv ( python -m venv venv && venv\Scripts\pip install flask )
start "" http://127.0.0.1:5055
venv\Scripts\python app.py
pause
