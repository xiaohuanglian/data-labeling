@echo off
rem ASCII-only on purpose: non-ASCII text inside a .cmd file can break on some
rem Windows machines, which is worse than ugly output.
chcp 65001 >nul
cd /d "%~dp0"
if not exist "%~dp0runtime\python.exe" (
    echo [!!] Missing runtime\python.exe - the package was not extracted completely.
    echo      Delete this folder, extract the whole zip again, then run this once more.
    pause
    exit /b 1
)
"%~dp0runtime\python.exe" -X utf8 "%~dp0diagnose.py"
echo.
echo Report file: the diagnosis report .txt written in this folder.
echo Send that whole file back (text, not a screenshot).
pause
