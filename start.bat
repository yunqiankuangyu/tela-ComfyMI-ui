@echo off
chcp 65001 >nul
cd /d "%~dp0"

REM ============================================================
REM  TELA Canvas - one-click launcher (RELEASE)
REM  No hardcoded paths. Python from PATH; tela / models / ffmpeg
REM  are auto-detected, or filled in on the setup page if not found.
REM  Override with env vars: TELA_BIN / TELA_MODELS / FFMPEG.
REM ============================================================
where python >nul 2>&1
if errorlevel 1 (
  echo [ERROR] Python not found. Install Python 3.8+ and add to PATH.
  pause
  exit /b 1
)

echo.
echo   TELA Canvas (release)
echo   Auto-detecting tela; setup page will appear if not found.
echo.

echo Starting TELA UI at http://127.0.0.1:8900 ...
python "%~dp0tela_canvas.py"
if errorlevel 1 (
  echo.
  echo [ERROR] Failed to start TELA UI.
  pause
)
