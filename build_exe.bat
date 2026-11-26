@echo off
chcp 65001 >nul
cd /d "%~dp0"
setlocal
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "PY="
py -3.12 -V >nul 2>nul
if not errorlevel 1 (
  set "PY=py -3.12"
  goto HAVE_PY
)
py -3 -V >nul 2>nul
if not errorlevel 1 (
  set "PY=py -3"
  goto HAVE_PY
)
python -V >nul 2>nul
if not errorlevel 1 (
  set "PY=python"
  goto HAVE_PY
)
echo.
echo 没找到 Python。请先安装 Python 3.12（安装时勾选 Add Python to PATH）。
pause
exit /b 1

:HAVE_PY
echo [1/3] 创建打包用的虚拟环境 .venv-build ...
%PY% -m venv .venv-build
if errorlevel 1 goto FAIL
call ".venv-build\Scripts\activate.bat"
if errorlevel 1 goto FAIL

echo [2/3] 安装依赖和 PyInstaller ...
python -m pip install -r requirements.txt pyinstaller==6.16.0
if errorlevel 1 goto FAIL

echo [3/3] 打包 DataLabeling.exe ...
python -m PyInstaller --clean --noconfirm data_labeling.spec
if errorlevel 1 goto FAIL
if not exist "dist\DataLabeling.exe" goto FAIL

echo.
echo 打包完成：dist\DataLabeling.exe
echo 双击它即可启动，浏览器会自动打开 http://127.0.0.1:8780
echo.
explorer "dist"
pause
exit /b 0

:FAIL
echo.
echo 打包失败。请把上面的错误信息发给我。
pause
exit /b 1
