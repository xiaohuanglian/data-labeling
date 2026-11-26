@echo off
cd /d "%~dp0"
set PORT=8780

py -3 -c "import sys" >nul 2>&1
if errorlevel 1 goto USE_PYTHON
set "PY=py -3"
goto INSTALL

:USE_PYTHON
set "PY=python"

:INSTALL
%PY% -m pip install -r requirements.txt
if not errorlevel 1 goto RUN
%PY% -m pip install --user -r requirements.txt
if not errorlevel 1 goto RUN
echo.
echo 依赖没装上，工具不会打开。请检查网络后重新双击本文件。
pause
exit /b 1

:RUN
%PY% app.py
if errorlevel 1 pause
