@echo off
rem Keep this file ASCII-only on purpose: Chinese text in a .cmd file breaks
rem on some Windows machines (codepage), and that is worse than ugly output.
chcp 65001 >nul
cd /d "%~dp0"
if not exist "%~dp0runtime\python.exe" (
    echo [!!] Missing runtime\python.exe - the package was not extracted completely.
    echo      Delete this folder, extract the whole zip again, then run it once more.
    pause
    exit /b 1
)
"%~dp0runtime\python.exe" -X utf8 "%~dp0诊断.py"
echo.
echo Report file: the txt file written in this folder (diagnosis report).
echo Send that file back (whole file, not a screenshot).
pause
