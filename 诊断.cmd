@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

if /i "%~1"=="/logged" goto checks

echo 正在诊断，大约十几秒，请不要关窗口……
cmd /c call "%~f0" /logged >"%~dp0诊断报告.txt" 2>&1
echo.
type "%~dp0诊断报告.txt"
echo.
echo ============================================================
echo 报告已存到：%~dp0诊断报告.txt
echo 把这个文件整篇发回给开发，再按上面「结论」里的提示处理。
echo ============================================================
pause
exit /b 0

:checks
set "PY="
if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
if not defined PY (
    where py >nul 2>&1
    if not errorlevel 1 set "PY=py"
)
if not defined PY (
    where python >nul 2>&1
    if not errorlevel 1 set "PY=python"
)

echo === 便携包结构（不用 Python 也能查的部分）===
if exist "%~dp0runtime\python.exe" (echo   [OK] runtime\python.exe) else (echo   [!!] 缺 runtime\python.exe，包没解压全)
if exist "%~dp0app\app.py" (echo   [OK] app\app.py) else (echo   [!!] 缺 app\app.py，包没解压全)
if exist "%~dp0双击开始.cmd" (echo   [OK] 双击开始.cmd) else (echo   [!!] 缺 双击开始.cmd)
if exist "%~dp0自检.cmd" (echo   [OK] 自检.cmd) else (echo   [!!] 缺 自检.cmd)
echo.

if not defined PY (
    echo   [!!] 找不到可用的 Python，上面这些就是全部结果。
    echo        便携包自带 runtime\python.exe 都不在，说明包肯定不完整：重新解压整包再试。
    exit /b 1
)

"%PY%" -X utf8 "%~dp0诊断.py"
exit /b %ERRORLEVEL%
