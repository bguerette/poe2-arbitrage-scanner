@echo off
setlocal
cd /d "%~dp0"
title PoE2 Arbitrage Scanner - Setup

echo ============================================================
echo   PoE2 Exchange Arbitrage Scanner - one-time setup
echo ============================================================
echo.

set "PYEXE="
py -3 --version >nul 2>nul
if not errorlevel 1 (
    set "PYEXE=py -3"
    goto :found_python
)
python --version >nul 2>nul
if not errorlevel 1 (
    set "PYEXE=python"
    goto :found_python
)
:found_python
if not defined PYEXE (
    echo [ERROR] Python 3 was not found.
    echo.
    echo Install Python 3.12 from https://www.python.org/downloads/
    echo   ^(tick "Add python.exe to PATH" in the installer^)
    echo or run:   winget install Python.Python.3.12
    echo.
    echo Then run setup.bat again.
    pause
    exit /b 1
)

echo Using Python: %PYEXE%
%PYEXE% --version
echo.

if exist ".venv\Scripts\python.exe" (
    echo Virtual environment .venv already exists - reusing it.
) else (
    echo Creating virtual environment in .venv ...
    %PYEXE% -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Could not create the virtual environment.
        pause
        exit /b 1
    )
)
echo.

echo Upgrading pip ...
".venv\Scripts\python.exe" -m pip install --upgrade pip
echo.

echo Installing required packages ^(this can take a few minutes^) ...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo [ERROR] Package installation failed. Check your internet connection
    echo and the messages above, then run setup.bat again.
    pause
    exit /b 1
)

echo.
echo ============================================================
echo   Setup complete!
echo   Start the app by double-clicking run.bat
echo.
echo   Optional: install Tesseract OCR for automatic stack counts:
echo   https://github.com/UB-Mannheim/tesseract/wiki
echo ============================================================
pause
endlocal
