@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\activate.bat" (
    echo The virtual environment was not found.
    echo Please double-click setup.bat first.
    pause
    exit /b 1
)

call ".venv\Scripts\activate.bat"

if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" main.py
) else (
    python main.py
    if errorlevel 1 pause
)
endlocal
