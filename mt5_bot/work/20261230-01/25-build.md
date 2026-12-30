# 구현 결과 — 20261230-01

## 바꾼 것
| 파일 | 내용 | 이유 |
|---|---|---|
| `bot/notify.py` `TradeLog` | `server_time` 열을 맨 끝에 추가 | 완료 기준 1. `time` 열은 그대로 (기준 2) |
| `bot/notify.py` `TradeLog` | 쓸 때마다 기존 파일의 머리글을 확인. 다르면 `<이름>.old-<날짜-시각>.csv` 로 이름을 바꿔 보존하고 새 파일 시작. 같은 이름의 보존 파일이 있으면 번호를 붙인다. 이름을 못 바꾸면 예외를 내고 옛 파일에 이어 쓰지 않는다. 0바이트 파일에는 머리글을 쓴다 | 기준 5 |
| `bot/engine.py` `_record`, `_key_for` | 모든 행에 `key` 를 채운다. 종목 처리 중의 청산은 그 종목의 `key` 를 직접 넘기고, `stop`·`closed_by_server`·일일한도 청산은 종목명으로 찾는다(현재 종목 일치 → 선물 root 일치, root 가 겹치면 긴 쪽) | 기준 3 |
| `bot/engine.py` `_server_time` | `broker.server_now(포지션 종목)` 값을 기록. 예외, `None`, 1970년(호가 없음)이면 빈칸 | 기준 1, 4 |
| `bot/engine.py` `_record` | 파일 기록이 실패해도 예외를 밖으로 내지 않는다. 못 쓴 행은 `bot.log` 에 남기고 "거래 기록 실패: ..." 알림을 보낸다 | 옛 파일 이름 바꾸기가 새 실패 지점(파일 잠김 등)이 되므로 기록 문제가 주문·청산·손절을 막지 않게 함 |
| `README.md` | 드라이런 절에 `time`/`server_time` 설명, 옛 파일 보존 안내 | 열 설명 |
| `docs/manual/playbooks.md` | "거래 기록 파일의 특성" 중 달라진 사실만 수정. 개정 이력은 적지 않음 | 지시서 5장 |
| `tests/test_trade_log.py` | 새 파일 | 아래 |

## 추가한 테스트
모두 `tests/test_trade_log.py`. 기존 테스트는 고치지 않았다. 매개변수 포함 19건.

- 기준 1·2
  - `test_open_and_close_rows_have_key_and_server_time`: `open`/`close` 행의 `key`, `server_time`. `time` 은 PC 시각
  - `test_server_time_is_last_column_and_others_unchanged`: 열 순서
  - `test_server_time_is_asked_for_the_traded_symbol`: 종목별 서버 시각을 각각 조회
  - `test_demo_rows_use_simulated_time`: 시뮬레이션에서 청산·손절 행의 시각이 가상 시세 시각과 같음
- 기준 3
  - `test_stop_row_key_on_first_cycle_after_restart`: 드라이런 재시작 직후 첫 사이클의 손절
  - `test_closed_by_server_row_has_key`, `test_daily_limit_close_row_has_key`
  - `test_rollover_rows_have_key`, `test_old_contract_stop_and_server_close_have_key`: 이전 월물
  - `test_key_lookup_prefers_exact_then_longest_root`: root 가 겹칠 때, 설정에 없는 종목일 때
- 기준 4
  - `test_server_time_failure_leaves_blank_and_trading_continues`: 예외 / `None` / 1970년 각각에서 진입·청산·손절 2건이 모두 처리되고 기록됨
  - `test_log_write_failure_does_not_stop_trading`: 파일 쓰기가 실패해도 손절 2건, 청산, 반대 진입이 이어짐
- 기준 5
  - `test_old_format_file_is_preserved_and_new_file_started`: 옛 파일이 바이트 단위로 같게 보존됨
  - `test_existing_backups_are_not_overwritten`, `test_old_file_untouched_when_it_cannot_be_renamed`
  - `test_current_format_file_is_appended`, `test_empty_file_gets_header`
- 기준 6: 데모 회귀(`tools/check.py`)로 확인

## 자동 검사
- tools/check.py 결과: 통과 (pytest 87건, 데모 거래 115건·비상손절 27건, 안전장치 이상 없음). 고치기 전에도 통과(68건, 115건·27건)
- 기준값 변경: 없음
- 데모 기록 직접 확인: `logs/demo_trades.csv` 231행(open 116, close 88, stop 27) 모두 `key`·`server_time` 이 채워짐. `server_time` 범위 2026-02-09T01:00 ~ 2026-03-06T22:45, `time` 은 실행한 시각

## 리스크에 영향이 있는 부분
- 진입·청산·손절·수량·필터의 판단 로직과 주문 요청은 바꾸지 않았다. `_close` 에 기록용 `key` 인자만 추가했다.
- **기록 실패 때의 흐름이 달라졌다.** 전에는 파일 쓰기 예외가 밖으로 나가 그 사이클이나 종목 처리가 끊겼다(예: 손절 기록이 실패하면 그 사이클의 나머지를 건너뜀). 이제는 끊기지 않고 이어진다. 정상 기록 때의 동작은 같다.
- 기록 한 건마다 서버 시각 조회(`symbol_info_tick`)가 한 번 늘었다. 주문이 끝난 뒤에 부른다.

## 확인하지 못한 것
- 실제 MT5 터미널에서의 `server_now` 값과 조회 실패 양상. 호가가 없을 때 시각이 0(1970년)으로 온다는 것은 추정이며, 방어용으로 빈칸 처리했다.
- Windows 에서 엑셀 등이 `trades.csv` 를 열어 둔 상태의 실제 동작. `PermissionError` 를 흉내 낸 테스트만 했다.
- 옛 형식 파일은 바로 전 형식(`server_time` 없는 것)으로만 시험했다.

## 감독관에게
- 새 알림 문구 "거래 기록 실패: ..." 가 하나 생겼다. 기존 문구는 바꾸지 않았다. 지시서의 "알림 문구를 바꾸지 않을 것"에 어긋난다고 보면 `_record` 의 `_notify_error` 한 줄을 빼면 된다(로그는 남는다).
- 설정에서 뺀 종목의 포지션은 대응하는 `key` 가 없어 빈칸이다. "모든 행" 기준의 유일하게 알려진 예외다. root 없이 월물을 고정한 선물에서 월물을 바꾼 경우의 옛 월물도 여기에 든다.
- 두 설정이 같은 `symbol` 을 쓰면(설정 검증이 막지 않음) `stop`·`closed_by_server`·일일한도 청산 행의 `key` 는 앞에 적힌 설정의 것이 된다.
- `server_time` 은 그 종목의 마지막 호가 시각이다. 호가가 뜸한 종목(만기 지난 월물, 휴장)은 실제보다 이를 수 있다. `closed_by_server` 는 체결 시각이 아니라 감지한 때의 값이다.
