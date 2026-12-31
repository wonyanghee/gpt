@echo off
cd /d "%~dp0"
echo [1/2] Installing packages...
python -m pip install -q pandas numpy pyyaml tzdata MetaTrader5
if errorlevel 1 (
  echo Python is not installed, not on PATH, or a package could not be installed.
  echo Install 64-bit Python from python.org and check "Add Python to PATH".
  pause
  exit /b 1
)
echo [2/2] Checking MT5 responses (no orders are sent)...
python check_mt5.py %*
if errorlevel 1 (
  pause
  exit /b 1
)
echo Done. The result is saved in logs\mt5_check.txt
pause
