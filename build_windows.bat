@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Creating Python virtual environment...
    python -m venv .venv
    .venv\Scripts\pip.exe install -r requirements.txt
)

echo Installing PyInstaller...
.venv\Scripts\pip.exe install --upgrade pyinstaller

echo Building standalone Windows executable...
.venv\Scripts\pyinstaller.exe --noconfirm --onefile --windowed ^
    --name JourneyOptimizer ^
    --add-data "data;data" ^
    gui.py

echo.
echo Build complete! Distribute: dist\JourneyOptimizer.exe
pause
