# 한텍 선물 자동매매 (G1)

한텍 마켓츠(Hantec Markets) MT5 계좌에서 **나스닥100(`US100`)**과 **금(`XAUUSD`)** 선물만 집중 거래하도록 맞춘 **G1 버전** 자동매매 패키지입니다. 전체 규칙은 [`docs/한텍_선물_자동매매_G1_노션정리.md`](docs/한텍_선물_자동매매_G1_노션정리.md)를 기준으로 합니다.

- **한텍 최적화:** `US100`(최대 스프레드 100pt), `XAUUSD`(최대 스프레드 80pt), `filling_mode` 및 `trade_stops_level` 자동 감지, MT5 서버 시간 → UTC 변환, 연결 끊김 자동 재접속
- **5대 종합 차트 분석 + 유동 구간 제어:** 일봉(D1)·1시간봉(H1)·5분봉(MACRO/MICRO 4패널), 볼린저밴드 2종, 장기·단기 추세선, 전일·장기·단기·시초가 박스 비교, 캔들 크기·꼬리 필터, 최소 봉 수 하한(`hardMinimumFloors`) 강제
- **리스크·운영 방어:** 짝수 2분할(Leg A/B), Leg A 익절 시에만 Leg B 본절, 전봉 손절 + 버퍼, 종목당 1세트, 최소 랏 위험 초과 시 진입 생략, 주문 전 증거금 확인(여유 증거금 50% 이내), 롤오버(KST 05:55~07:10)·경제지표 차단, 평가금액 기준 일일 3% 잠금(뉴욕 17시 교체), 텔레그램 알림

## 실행

```bat
install_windows.bat
.venv\Scripts\python live_ai_trader.py --demo-run   :: 오프라인 검증 (항상 DRY_RUN, 주문 미발송)
.venv\Scripts\python tests\test_broker_mock.py      :: 주문·본절 로직 검증 (MT5 불필요)
.venv\Scripts\python live_ai_trader.py              :: .env의 EXECUTION_MODE로 실행 (권장: DEMO 1~2주)
```

## vectorbt 백테스트

```bat
:: 1) 한텍 MT5에서 과거 시세 내보내기 (data\US100_M5.csv, _H1, _D1 — UTC, 스프레드 포함)
.venv\Scripts\python export_mt5_history.py --symbols US100,XAUUSD --from 2026-01-01 --to 2026-12-15

:: 2) 현재 설정 그대로 전체 기간
.venv\Scripts\python backtest_vbt.py --symbol US100

:: 3) 노션 원칙: 상반기에서 조합 선정 → 같은 조건으로 하반기 별도 계좌 검증
.venv\Scripts\python backtest_vbt.py --symbol XAUUSD --split 2026-07-01 --sweep

:: 4) 강의 해석 변형 비교: 밴드 돌파형/반전형/둘 다 × 시간봉 비중(US100은 H1 전용 추가)
.venv\Scripts\python backtest_vbt.py --symbol US100 --split 2026-07-01 --compare

:: 오프라인 동작 확인(합성 데이터 — 수익 수치는 의미 없음) / 체결 규칙 테스트
.venv\Scripts\python backtest_vbt.py --synthetic
.venv\Scripts\python tests\test_backtest_sim.py
```

- **신호:** 실매매와 같은 `analyze_comprehensive`를 봉마다 호출합니다(미래 데이터 차단 검증 포함).
- **체결:** 다음 봉 시가 진입, 2분할(TP1/TP2), Leg A 익절 후 Leg B 본절, 손절·익절이 같은 봉이면 손절 우선, 매도 청산은 Ask(+봉 스프레드), 종목당 1세트, 블랙아웃·스프레드 상한·평가금액 기준 일일 손실 잠금을 반영합니다.
- **집계:** vectorbt `Portfolio.from_orders`로 손익·낙폭·샤프를 계산하고, 자체 시뮬레이션 손익과 일치하는지 매번 대조합니다. 롱·숏 성과를 따로 출력합니다.
- **스윕(`--sweep`):** 최소 점수(60·65·70·75) × TP1 RR(1.0·1.5·2.0) × TP2 RR(2.5·3.5·5.0). 선정 구간 순손익 1위(동률이면 낙폭이 작은 쪽)를 골라 검증 구간에 그대로 적용하고, 검증 구간이 손실이거나 거래가 없으면 "채택 보류"로 표시합니다.
- **변형 비교(`--compare`):** 같은 기간·같은 파라미터로 변형별 신호를 다시 계산해 선정 구간 1위를 고르고 검증 구간 결과로 판정합니다. 변형당 신호 계산 시간이 들며(합성 60일 기준 약 30초), **실매매 설정은 자동으로 바꾸지 않습니다.**
- **결과:** `reports\{심볼}_{시각}\` 폴더에 `summary.json`, 거래 내역 CSV, 자산·낙폭 차트 PNG, 스윕 표 CSV가 저장됩니다.
- **실매매와 다른 점:** AI 심사는 기본 미적용(`--ai mock`은 MOCK 규칙 적용), 랏 반올림·최소 랏·스탑 레벨 미반영, 손익은 "가격 1 × 수량 1 = 1달러"로 계산하므로 수익률·낙폭·PF·승률 같은 비율 지표 위주로 보세요.

## r1 개정 (2026-12-17 검토 반영)

| 구분 | 수정 내용 |
|---|---|
| 분석 | 박스·추세선에서 신호 봉 제외(돌파 판정 성립), H1·D1은 신호 시점에 확정된 봉만 사용, S1을 120이평 눌림 반등으로 변경, 긴 꼬리 감점 항상 적용, 전봉 손절 = 신호 완성봉 저·고점 |
| 주문 | 매매별 고유 매직 번호, 종목당 보유 세트 제한, 주문 결과 확인(A 실패 시 B 미발주·B 1회 재시도), 손절 버퍼 적용 후 실제 진입가 기준 TP 재계산, 랏 내림 처리·최소 랏 위험 초과 시 생략 |
| 본절 | Leg A가 TP로 청산된 경우에만 Leg B 본절 이동, 스탑 레벨 위반 시 다음 주기 재시도 |
| 운영 | 일일 손실은 평가금액 기준·뉴욕 17시 교체, MT5 서버 시간대 변환(`MT5_SERVER_UTC_OFFSET_HOURS`), 경제지표 블랙아웃 형식 검증 |
| 보안 | Gemini API 키를 URL이 아닌 헤더로 전달하고 오류 메시지에서 키를 가림 |
| 검증 | `--demo-run`을 DRY_RUN으로 강제하고 미래 데이터 차단·박스 돌파·거래일 교체 검증 추가, `tests/test_broker_mock.py` 추가 |
