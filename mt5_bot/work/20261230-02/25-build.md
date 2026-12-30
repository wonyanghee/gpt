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

## 보완 1회차
`00-order.md` 개정 1(G~K)과 `30-verify.md` 문제 1, 2, 3, 6 을 반영했다. 문제 4, 5 는 지시대로 고치지 않았다.

### 바꾼 것
| 파일 | 내용 | 기준 |
|---|---|---|
| `bot/broker.py` `positions`, `daily_pnl`, 새 내부 함수 `_rows` | 조회 결과가 `None` 이고 `last_error()` 가 성공 코드(1)가 아니면 `BrokerError`. `None` 이어도 성공이면 "없음" | G, H |
| `bot/broker.py` `open_position` | 호가 단위로 반올림한 손절가가 매수는 진입가 이상이거나 0 이하, 매도는 진입가 이하이면 주문하지 않고 `ok=False` | J |
| `bot/engine.py` `_roll_over` | 청산 뒤 다시 조회해 이전 월물이든 새 월물이든 남아 있으면 재진입하지 않음. 이전 월물이 여러 개여도 재진입은 1개(조회 순서상 첫 번째)만 하고 알림. 확인 조회가 실패하면 그 사이클은 이 종목을 더 처리하지 않음 | G, I |
| `bot/engine.py` `run_once` | 한도 전량청산은 다시 조회하지 않고 사이클 첫 조회 결과를 사용. 조회 예외로 전량청산이 막히는 지점을 줄임 | D, G |
| `README.md` | 조회 실패 처리, 종목당 1포지션 설명 | |
| `tests/fake_mt5.py` | 가짜 `MetaTrader5` 모듈 (헤징 계좌) | |

G-1 은 엔진을 고치지 않아도 성립한다. 봉을 "판단 끝"으로 표시하기 전에 포지션을 조회하므로, 조회가 예외를 내면 표시되지 않는다. 테스트로 고정했다.

### 추가한 테스트
`tests/test_mt5_failures.py` (실제 `MT5Broker` + 가짜 모듈)
- G `test_query_failure_at_any_point_never_doubles_positions`: 6개 상황(미보유, 보유, 청산 대기, 롤오버, 롤오버 대기, 한도 청산) × 한 사이클의 1~5번째 포지션 조회 × 한 번만/그 뒤 계속 실패 × 청산 성공/거부 = 120건. 포지션이 2개가 되지 않고, 실패한 사이클에 진입이 없고, 가짜 "서버측 청산" 행이 없고, 회복 뒤 청산이 이어지는지 확인. 5번째 조회는 롤오버 재진입이 이미 끝난 뒤라 "진입 없음" 확인에서만 뺐다.
- G `test_positions_failure_raises_and_empty_is_empty`, `test_entry_works_when_there_is_really_no_position`, `test_unknown_positions_after_roll_close_skip_reopen`
- G-1 `test_new_bar_is_judged_after_recovery_within_the_same_bar`
- H `test_daily_pnl_raises_on_failed_queries`, `test_daily_pnl_is_zero_without_deals`, `test_no_entry_while_daily_loss_is_unknown`
- J `test_stop_equal_to_entry_after_rounding_is_refused`, `test_stop_rounded_to_zero_is_refused`, `test_tiny_atr_entry_is_notified_not_sent`

`tests/test_exit_retry.py`
- I `test_no_reopen_when_new_contract_is_already_held`, `test_several_old_positions_reopen_only_one`
- K `test_same_ticket_with_other_direction_or_symbol_is_not_closed`
- 기존 테스트 2건을 새 동작에 맞춤: 알림 문구("남아"→"있어"), 한도 청산의 조회가 한 번 줄어 빈 조회 횟수를 2→1 로 바꿈. 확인하는 결과(주문·보유)는 그대로다.

검출력: 보완 전 코드에 새 테스트를 돌리면 G~J 의 테스트가 실패한다(K 는 테스트만 추가라 통과). 새 코드에 결함 11종을 하나씩 넣으면(종목 비교 제거, 방향 비교 제거 포함) 11종 모두 잡힌다.

### 자동 검사
- tools/check.py 결과: 통과 (281건, 데모 115건 / 27건, 안전장치)
- 기준값 변경: 없음
- 이 작업 시작 전(`7fa2c67`)과 데모 비교: JSON 바이트까지 같음. 거래 기록 231행이 `time` 외 모두 같음.

### 리스크에 영향이 있는 부분
- **청산이 새로 멈추는 경로가 있다 (H 의 결과, 재현함)**: 거래 내역 조회(`history_deals_get`)만 실패하면 전에는 손실 0 으로 보고 계속 진행해 반대 신호 청산을 했다. 이제는 그 사이클이 손익 조회에서 끝나 **새 반대 신호 청산, 롤오버 청산, 한도 청산을 하지 않는다**.
  - 같은 봉 안에서 회복되면 그때 청산한다.
  - 새 봉이 나온 뒤에 회복되면, 지난 봉에만 있던 청산 신호는 잃는다. 다음 반대 신호나 손절까지 보유한다.
  - 이미 대기 중인 청산 재시도는 손익 조회보다 먼저 하므로 계속된다. 서버 손절도 그대로 있다.
  - 문제 4 와 같은 구조라 "하지 않는 것"에 해당한다고 보고 고치지 않았다.
- 포지션 조회가 실패하는 사이클에는 무엇을 보유했는지 몰라 청산도 하지 않는다. 전에도 빈 목록이어서 청산하지 못했다.
- `positions_get()` 이 실제로는 포지션이 없는데 `None` 과 오류 코드를 함께 준다면 봇이 매 사이클 멈춘다. 진입하지 않는 쪽이라 안전하지만 매매가 되지 않는다.

### 확인하지 못한 것
- 실제 MT5 의 `last_error()` 값. 성공이 1 이고 조회마다 갱신된다는 것은 라이브러리 지식에 따른 전제다.
- 네팅 계좌의 실제 동작. K 는 가짜 브로커로만 확인했다.

### 감독관에게
- **H 로 생긴 청산 경로를 어떻게 할지 판단이 필요하다.** `developer.md` 의 "청산과 손절은 어떤 필터로도 막지 않습니다"와 부딪힌다. 손익 조회가 실패하면 신규 진입만 막고 청산과 롤오버 청산은 계속하게 하면 해결되고, 문제 4 의 손익 조회 부분도 함께 풀린다. `engine.py` 만 고치면 된다. 이 작업에 넣을지 별도 작업으로 할지 정해 달라.
- 같은 종목 포지션이 이미 2개인 상태로 시작하면 반대 신호 때 하나만 청산하고 반대로 진입하는 기존 동작은 그대로다(`30-verify.md` 문제 2 의 "이어지는 문제"). 개정 1 에 없어 고치지 않았다.
- 데모 실행으로 `logs/demo_trades.csv` 를 다시 덮어썼다.

## 보완 2회차
`00-order.md` 개정 2(L~L-3)를 반영했다. 1회차에서 보고한 "거래 내역 조회가 실패하면 청산이 멈추는" 경로가 없어졌다. 1회차에 쓴 재현 스크립트로 확인했다(실패한 사이클에 바로 청산).

### 바꾼 것
| 파일 | 내용 | 기준 |
|---|---|---|
| `bot/engine.py` `run_once` | 기준 종목 확인과 손익 조회의 예외를 잡아, 알림(중복 억제)을 보내고 그 사이클의 신규 진입만 막음. 청산 재시도·반대 신호 청산·롤오버 청산은 계속함 | L |
| `bot/engine.py` `run_once` | 마지막으로 손익 확인에 성공했을 때의 정지 여부를 기억(`_last_halted`). 손익을 모를 때는 이 값이 정지였을 때만 전량청산을 계속함 | L-1 |
| `bot/engine.py` `_process_symbol` | 인자를 "진입을 막는 이유"와 "롤오버 재진입 허용"으로 바꿈. 손익을 모르거나 정지 상태이면 `close_all_on_daily_limit: true` 일 때만 재진입을 막음 | L-2 |
| `README.md` | 손익을 모를 때의 동작, 보류한 진입 신호를 되살리지 않는다는 설명 | L-3 |
| `tests/fake_mt5.py` | 종목별 호가 조회 실패, 날짜 이동 추가 | 테스트 |

### 추가한 테스트
`tests/test_mt5_failures.py` 41건. 실제 `MT5Broker` 로 네 가지 실패를 각각 시험한다: 거래 내역 조회, 손익 계산 안의 포지션 조회, 기준 종목 호가 조회, 기준 종목 월물 찾기.
- L `test_opposite_signal_exit_runs_without_pnl_but_entry_does_not`: 청산은 하고 진입은 안 함. 회복 뒤 같은 봉의 신호는 되살리지 않고 다음 봉은 정상 진입(L-3)
- L `test_exit_retry_runs_without_pnl`: 연속 3사이클 실패 중에도 재시도
- L·L-2 `test_rollover_without_pnl`: 이전 월물은 청산. 재진입은 `true` 이면 없음, `false` 이면 있음
- L-1 `test_liquidation_continues_without_pnl_when_already_halted`, `test_liquidation_does_not_start_without_pnl`(첫 사이클 / 정지 아님 / 어제 정지 후 오늘 해제 확인)
- L `test_no_entry_slips_through_after_the_limit_is_exceeded`: 한도를 넘긴 상태에서 실패와 회복이 번갈아도 주문 0건
- L `test_unknown_pnl_alert_is_sent_with_dedupe`: 문구가 매번 같고 중복 억제가 적용됨

기존 테스트 2건은 "손익 조회가 실패하면 사이클이 예외로 끝난다"는 옛 전제를 새 동작에 맞췄다(`test_no_entry_while_daily_loss_is_unknown`, `test_exit_retry_survives_quote_failures_and_empty_position_query`). 확인하는 주문 결과는 그대로다.

검출력: 1회차 코드에 새 테스트를 돌리면 새 동작을 확인하는 테스트가 실패한다. 새 코드에 결함 8종을 하나씩 넣으면 8종 모두 잡힌다.

### 자동 검사
- tools/check.py 결과: 통과 (322건, 데모 115건 / 27건, 안전장치)
- 기준값 변경: 없음
- 작업 시작 전(`7fa2c67`)과 데모 비교: JSON 바이트까지 같음. 거래 기록 231행이 `time` 외 모두 같음.

### 리스크에 영향이 있는 부분
- **손익을 모를 때도 진입 주문이 나가는 경우가 하나 있다**: `close_all_on_daily_limit: false`(기본값)의 롤오버 재진입. L-2 에서 정한 동작이다.
- **자정을 넘기는 경우**: 한도 정지와 전량청산 중에 손익 조회가 실패한 채 날짜가 바뀌면, 조회가 회복될 때까지 전량청산을 계속한다. 날짜도 손익 조회로 알기 때문이다. L-1 의 "직전에 확인된 상태"를 그대로 따른 결과다(코드 읽기로 판단).
- **재시작 직후 손익 조회가 실패하면** 직전 상태가 없으므로 전량청산을 하지 않고 진입만 막는다.
- **청산이 여전히 멈추는 경우** (이번 범위 밖): 사이클 첫 포지션 조회 실패(무엇을 보유했는지 모름), 그 종목의 거래 가능한 월물을 찾지 못할 때(개정 2 에서 제외), 그 종목의 시세 조회 실패(반대 신호를 계산할 수 없음). 이미 대기 중인 청산 재시도는 첫 번째 경우에만 멈춘다.

### 확인하지 못한 것
- 1회차와 같다(실제 MT5 의 `last_error()` 값, 네팅 계좌, 실제 서버 응답).

### 감독관에게
- 1회차의 "리스크에 영향이 있는 부분" 첫 항목과 "감독관에게" 첫 항목은 이번 수정으로 해결됐다.
- 데모 실행으로 `logs/demo_trades.csv` 를 다시 덮어썼다.
