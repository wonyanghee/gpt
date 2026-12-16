@echo off
chcp 65001 > nul
echo ================================================================
echo  한텍 선물 자동매매 (G1) 설치 — US100 · XAUUSD 전용
echo ================================================================
python -m venv .venv
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt
if not exist .env copy .env.example .env
echo.
echo [G1 설치 완료]
echo 1. .env 파일에 GEMINI_API_KEY 및 한텍 MT5 경로를 확인하세요.
echo 2. 검증 테스트: .venv\Scripts\python live_ai_trader.py --demo-run
echo 3. 한텍 데모 실행: .venv\Scripts\python live_ai_trader.py
pause
