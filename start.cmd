@echo off
"%~dp0.venv\Scripts\python.exe" -X utf8 -m disport %*
if errorlevel 1 pause
