@echo off
chcp 65001 >nul
setlocal
set "PYTHONUTF8=1"
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" goto INSTALL
py -3 -m venv .venv
if not errorlevel 1 goto INSTALL
python -m venv .venv
if errorlevel 1 goto ERROR

:INSTALL
if exist ".venv\.requirements.txt" (
  fc /b requirements.txt ".venv\.requirements.txt" >nul 2>&1
  if not errorlevel 1 goto RUN
)
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto ERROR
copy /y requirements.txt ".venv\.requirements.txt" >nul

:RUN
".venv\Scripts\python.exe" app.py %*
if errorlevel 1 goto ERROR
exit /b 0

:ERROR
echo 请检查 Python 3 是否已安装，以及首次安装依赖时网络是否可用。
pause
exit /b 1
