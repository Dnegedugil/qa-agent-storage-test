@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
where python >nul 2>nul
if errorlevel 1 goto nopython
python "%SCRIPT_DIR%..\tools\qa.py" %*
exit /b %ERRORLEVEL%
:nopython
echo Python not found. Install Python or ask the runtime owner. 1>&2
exit /b 2
