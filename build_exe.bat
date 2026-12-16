@echo off
cd /d "%~dp0"
python -m PyInstaller --noconfirm --clean --onefile --windowed --name StressTerm --icon assets\stressterm.ico --add-data "assets\stressterm.ico;assets" --add-data "assets\stressterm.png;assets" --add-data "assets\github-icon.svg;assets" --add-data "assets\github-icon.png;assets" --add-data "stressterm\web_ui\index.html;stressterm\web_ui" --collect-all webview --collect-all pythonnet --collect-all clr_loader main.py
if %ERRORLEVEL% NEQ 0 (
    echo Build failed!
    exit /b %ERRORLEVEL%
)
echo Build succeeded: dist\StressTerm.exe
