@echo off
chcp 65001 > nul
cd /d "%~dp0"
if not exist logs mkdir logs
set G1_RESTARTS=0
echo ================================================================
echo  한텍 선물 자동매매 (G1) 실행 - 비정상 종료 시 30초 후 자동 재시작
echo  종료: 이 창에서 Ctrl+C
echo ================================================================

:loop
.venv\Scripts\python live_ai_trader.py
set CODE=%ERRORLEVEL%
if "%CODE%"=="0" goto end
if "%CODE%"=="3" goto fatal
set /a G1_RESTARTS+=1
echo [%date% %time%] 종료 코드 %CODE% - 30초 후 재시작 (%G1_RESTARTS%회)>> logs\restart.log
echo 종료 코드 %CODE% - 30초 후 재시작합니다 (%G1_RESTARTS%회). 멈추려면 Ctrl+C
timeout /t 30 /nobreak > nul
goto loop

:fatal
echo.
echo [중지] 설정 오류, 실계좌 안전 차단 또는 중복 실행입니다. 재시작하지 않습니다.
echo        logs\hantec_g1.log 를 확인하세요.
pause
exit /b 3

:end
echo G1 정상 종료
