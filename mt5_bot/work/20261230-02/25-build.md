# 구현 결과 — 20261230-02

## 바꾼 것
| 파일 | 내용 | 이유 |
|---|---|---|
| `bot/engine.py` `run_once` | 끝나지 않은 반대 신호 청산을 사이클 맨 앞(일일 손익·시세 조회 전)에서 다시 시도 | A |
| `bot/engine.py` `run_once` | `close_all_on_daily_limit: true` 이고 정지된 날이면 사이클마다 남은 봇 포지션을 청산 시도. 한도 알림은 처음 한 번 | D, E |
| `bot/engine.py` `_close` | 청산 예외를 거부와 똑같이 "청산 실패" 알림(중복 억제)으로 처리하고 `False` 반환. 한 티켓은 한 사이클에 한 번만 시도 | A, C, D, E |
| `bot/engine.py` `_close` | 체결 수량이 포지션보다 적으면 끝나지 않은 것으로 처리. 체결된 만큼만 기록하고 사유에 "(일부 체결)" 표시 | A-1, C (나머지 포지션이 남아 있으므로) |
| `bot/engine.py` `_process_symbol` | 청산 실패 시 대기 목록에 등록. 대기 중인 포지션이나 이전 월물이 있으면 진입하지 않음 | A-1, C |
| `bot/engine.py` `_roll_over` (분리) | 이전 월물 청산을 새 월물 시세 조회보다 먼저 함. 모두 청산된 것을 다시 조회해 확인한 뒤에만 재진입. 손절가를 계산할 수 없으면 알림만 보냄 | B-1, C |
| `bot/engine.py` `valid_atr`, `stop_price`, `_open` | ATR·손절가가 무효면 주문 없이 알림 | B |
| `bot/backtest.py` | 위 두 함수를 같이 사용. ATR 이 무효인 전략은 건너뛰고 다음 전략을 봄(라이브와 동일) | B |
| `README.md` | 재시도, 롤오버, 한도 청산, 무효 손절가 설명 | 동작 변경 |
| `tests/fakes.py` | 가짜 브로커에 티켓별 청산 실패(거부 / 예외 / 일부 체결) 추가 | 테스트 |
| `tests/test_exit_retry.py` | 새 테스트 | 테스트 |

## 동작 세부 (지시서에 없어 정한 것)
- **재시도 중에 완성된 봉**: 첫 사이클에 재시도가 성공하면 그 봉의 신호로 정상 진입한다. 첫 사이클에 실패하면 그 봉은 "판단 끝, 진입 보류"가 되어, 같은 봉 안에서 나중에 청산돼도 진입하지 않는다.
- **엉뚱한 포지션 방지**: 재시도는 매번 포지션을 새로 조회해, 대기 목록과 티켓·종목·방향이 모두 같을 때만 한다. 조회에 없으면 주문을 보내지 않는다. 대기 표시는 청산 성공 때만 지운다. MT5 는 포지션 조회 실패도 빈 목록으로 돌려주므로, 안 보인다고 지우면 재시도를 잃기 때문이다.
- **반대 신호가 난 이전 월물**은 늦게 청산돼도 새 월물로 재진입하지 않는다.
- **롤오버 재진입도 한 번만** 시도한다. 이전 월물이 여러 개인데 일부만 청산되면, 먼저 청산된 것의 재진입은 포기하고 알림을 보낸다.
- **한도 청산은 정지된 날에만** 재시도한다(지시서 문구대로). 날짜가 바뀌면 남은 포지션은 평소대로 전략 신호와 손절로 관리한다.
- **새 월물의 봉이 전략 준비 봉 수보다 적어도** ATR 이 유효하면 재진입한다. 봉이 찰 때까지는 반대 신호 청산이 없고 비상 손절만 있다. 전에는 봉이 찰 때까지 이전 월물을 청산하지 않았다.

## 프로세스가 재시작되면 (코드 읽기로 판단)
재시도 상태는 메모리에만 있다.
| 상태 | 재시작 뒤 |
|---|---|
| A. 반대 신호 청산 대기 | 사라진다. 첫 사이클에 최신 봉을 다시 판단하므로 청산 신호가 그 봉에 있으면 청산한다. 이미 지난 봉의 신호였다면 다음 반대 신호나 손절까지 보유한다 |
| C. 이전 월물 청산 | 이어진다 (보유 포지션을 보고 판단). 단, 반대 신호 표시는 사라져 청산 뒤 재진입할 수 있다 |
| D. 한도 정지와 전량청산 | 정지 상태가 사라진다. 손익이 아직 한도를 넘으면 다시 정지·청산하고 알림도 한 번 더 간다. 한도 안으로 회복됐으면 청산이 이어지지 않고 신규 진입도 풀린다 (정지 상태가 저장되지 않는 것은 기존 동작) |

## 추가한 테스트
`tests/test_exit_retry.py` 55건. "거부·예외"는 두 경우를 모두 시험한다.
- A `test_exit_is_retried_every_cycle_until_done`: 같은 봉과 신호가 사라진 새 봉에서도 재시도, 성공하면 끝 (거부·예외)
- A `test_retry_ends_when_position_is_gone_and_new_position_is_untouched`: 포지션이 없어지면 끝, 다른 티켓은 그대로
- A `test_exit_retry_survives_quote_failures_and_empty_position_query`: 손익·시세 조회가 실패해도 청산, 빈 조회 뒤에도 재개
- A `test_failed_exit_does_not_block_other_symbol`: 다른 종목은 정상 처리 (거부·예외)
- A-1 `test_no_entry_from_old_bar_after_late_exit` (거부·예외), `test_new_bar_signal_is_used_when_retry_succeeds_on_it`, `test_partial_close_is_not_treated_as_done`
- B `test_invalid_atr_blocks_entry_and_notifies`(NaN, ±무한대, 0, 음수 × 매수·매도), `test_non_positive_stop_blocks_entry`, `test_stop_price_boundaries`
- B `test_backtest_skips_invalid_atr`, `test_backtest_skips_non_positive_stop`, `test_next_strategy_is_used_when_first_has_invalid_atr`(라이브와 백테스트가 같은 선택)
- B-1 `test_rollover_without_valid_stop_closes_only`: 봉 부족 / ATR 0 / 시세 조회 실패
- C `test_no_new_contract_while_old_one_remains`(거부·예외·일부 체결), `test_one_remaining_old_position_blocks_reopen_of_the_other`, `test_old_contract_with_exit_signal_is_not_reopened`, `test_rollover_reopen_is_not_retried`
- D `test_daily_limit_liquidation_is_retried`, `test_liquidation_failure_does_not_stop_the_cycle`(각각 거부·예외), `test_liquidation_blocks_rollover_reopen`, `test_liquidation_stops_on_the_next_day`
- C·D `test_rollover_does_not_reopen_what_should_only_be_closed`: 포지션 조회가 잠깐 비어 앞 단계를 건너뛰어도 재진입하지 않음
- D-1 `test_daily_limit_default_keeps_positions`
- E `test_repeated_failure_alert_is_deduplicated`: 실제 `TelegramNotifier` 로 5회 실패 시 전송 1건, 10분 뒤 다시 1건 (전송 함수만 가짜)
- F 는 기존 테스트와 데모 회귀로 확인

테스트의 검출력: 스크래치 사본에서 변경 전 코드에 새 테스트를 돌리면 48건 중 37건 실패(마지막 7건을 추가하기 전에 실행). 새 코드에 결함 10종을 하나씩 넣으면 10종 모두 실패하는 테스트가 있다.

## 자동 검사
- tools/check.py 결과: 통과 (142건, 데모 115건 / 27건, 안전장치)
- 기준값 변경: 없음
- 변경 전후 데모 비교: `--export` JSON 이 바이트까지 같음. 거래 기록 231행이 `time` 열을 빼고 모두 같음.

## 리스크에 영향이 있는 부분
- **청산 주문이 되풀이된다**: 거부가 계속되면 `poll_seconds`(기본 10초)마다 청산 주문을 보낸다. 장 마감 중에도 계속 보낸다.
- **같은 티켓에 청산 주문이 두 번 갈 수 있는 경우**: 응답을 못 받았지만 실제로는 체결됐고, 다음 사이클의 포지션 조회에도 아직 남아 보일 때. MT5 청산 요청에는 포지션 티켓이 들어가므로 서버가 거부할 것으로 추정한다(확인하지 못함).
- **롤오버 순서**: 이전 월물 청산 뒤에 새 월물 시세를 조회한다. 조회가 일시적으로 실패하면 청산만 되고 재진입은 없다(B-1 대로, 알림 있음). 전에는 다음 사이클에 둘 다 했다.
- 손절: 무효 손절가 차단 추가. 유효한 경우의 계산은 같다. 수량 계산과 설정 검증은 건드리지 않았다.

## 확인하지 못한 것
- 실제 MT5 의 주문 거부·일부 체결·이미 닫힌 티켓에 대한 응답. MT5 가 없다.
- 청산 직후 `positions_get` 에 닫힌 포지션이 잠깐 남아 보이는지. 그렇다면 롤오버 재진입을 건너뛰고 알림만 간다(중복 보유를 막는 쪽을 택함).
- 실제 텔레그램 전송, 라이브 실행 스크립트를 통한 흐름(실행 금지).

## 감독관에게
- **매뉴얼 개정 필요**: `developer.md` 의 "주문 실패는 알림을 보내고 넘어갑니다. 같은 봉에서 자동으로 재주문하지 않습니다"는 이제 진입에만 맞다. 청산은 재시도한다.
- **지시서보다 더한 것 두 가지**: 일부 체결을 청산 미완료로 처리했다. 백테스트에 ATR 뿐 아니라 손절가 0 이하 조건도 맞췄다. 후자 때문에 가격이 0 근처나 음수인 과거 조정 선물 데이터는 진입이 빠질 수 있다.
- **범위 밖이라 고치지 않은 것**
  - `broker.py` `positions` 는 조회 실패를 "포지션 없음"과 구분하지 않는다. 실패한 순간에 새 봉 신호가 있으면 보유 중에도 또 진입할 수 있다(기존 결함, 코드 읽기). 별도 작업을 권한다.
  - `MT5Broker.open_position` 이 손절가를 소수 자릿수로 반올림하므로, ATR 이 호가 단위보다 작으면 엔진 검사를 통과한 뒤 손절가가 진입가와 같아질 수 있다.
  - 일일 손익 조회가 실패하면 그 사이클의 한도 청산과 종목 처리는 건너뛴다(앞 작업 문제 1). A 의 재시도는 그 전에 하므로 영향이 없다.
  - 정지 상태와 청산 대기를 파일에 저장하면 재시작 문제가 없어진다.
- 데모 실행으로 `logs/demo_trades.csv` 를 덮어썼다.
