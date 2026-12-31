# 구현 결과 — 20261230-03

## 바꾼 것
| 파일 | 내용 | 이유 |
|---|---|---|
| `bot/engine.py` `_open`, `_process_symbol` | 주문을 보내기 직전에 그 종목을 표시하고, 표시된 종목은 그 사이클에 신규 진입하지 않음 (성공·거부·예외 동일) | A |
| `bot/engine.py` `_roll_over` | 재진입 주문 중 예외가 나면 알림을 보내고 그 종목의 나머지 처리(청산 판단)를 계속함. 주문 전 오류는 전처럼 처리 | A, C |
| `bot/engine.py` `unlisted`, `_positions`, `_listed` | 성공한 진입 주문의 포지션을 기억하고, 봇의 포지션 조회에 나타나면 지움. 남아 있는 동안 그 종목의 신규 진입과 롤오버 재진입을 보류 | B |
| `bot/engine.py` `_expire_unlisted`, `APPEAR_TIMEOUT`, `clock` | 60초 넘게 안 보이면 "서버측 청산" 기록과 알림 1건을 남기고 보류를 풂. `Engine(clock=...)` 로 시계를 바꿀 수 있음 | B, D |
| `bot/engine.py` `run_once` | 대기 중인 포지션은 안 보여도 "서버측 청산"으로 기록하지 않음. 드라이런 손절이 나면 대기도 끝냄 | D |
| `bot/engine.py` `_process_symbol` | 대기 중인 포지션에 반대 신호가 나면 청산 재시도 목록에 넣어, 목록에 나타나는 사이클에 청산 | C |
| `check_mt5.py`, `check_mt5.bat` (새 파일) | MT5 응답 점검 | G~L |
| `README.md` | 점검 방법, 진입 보류 설명 | 동작 변경 |
| `tests/` | 새 파일 2개. 기존 테스트 3건 수정(아래) | 테스트 |

`broker.py`, 전략, 수량, 설정 항목, `backtest.py`, `tools/baseline.json` 은 바꾸지 않았다. 문제 7(접수 응답)도 고치지 않았다.

## 동작 세부 (지시서에 없어 정한 것)
- **60초는 "성공한 조회에서 처음 안 보인 때"부터** 잰다. 주문 시각부터가 아니다. 보통 주문 뒤 약 70초에 풀린다. 조회 실패가 이어지다가 회복된 첫 조회에서 바로 풀리지 않게 하려는 것이다. 정확히 60초까지는 보류한다.
- **재진입이 거부돼도 그 봉의 신호는 버린다.** 신규 진입은 다음 새 봉부터 한다.
- **재진입한 사이클에 반대 신호가 있으면** 새 포지션을 청산만 하고 반대 방향으로 진입하지 않는다(A 의 문구대로). 전에는 반대로 진입했다.
- **해제 알림은 종료 알림과 합쳐 1건**이다. `trades.csv` 의 사유에도 같은 문구가 들어간다.
- 성공 응답에 티켓이 없으면 종목과 방향으로 찾는다.
- 점검 스크립트는 모듈을 감싸 `order_send` 를 부르면 오류가 나게 했다. 터미널 버전은 봇의 기준이 없어 항상 "확인 필요"다.
- 점검 종료 코드: 연결 실패 1, 점검을 마치면 "다름"이 있어도 0.

## 추가한 테스트
`tests/test_entry_hold.py` 27건, `tests/test_check_mt5.py` 50건.
- A `test_no_entry_in_the_cycle_that_sent_a_reopen_order`(성공, 거부, 예외, 예외인데 체결 × 같은·반대 방향), `test_entry_resumes_on_next_bar_after_rejected_reopen`, `test_error_before_the_reopen_order_is_not_swallowed`
- B `test_entry_is_held_until_the_new_position_is_listed`(일반 진입, 재진입), `test_hold_ends_after_timeout_with_one_alert`, `test_failed_position_queries_do_not_count_as_missing`, `test_hold_applies_only_to_that_symbol`, `test_success_without_ticket_is_held_and_matched_by_symbol`, `test_failed_entry_does_not_start_a_hold`
- C `test_exit_signal_while_unlisted_closes_as_soon_as_it_appears`, `test_exit_retry_of_other_position_runs_during_hold`, `test_rollover_close_runs_during_hold_but_reopen_does_not`, `test_daily_limit_liquidation_runs_during_hold`, `test_exit_signal_still_closes_the_position_reopened_in_the_same_cycle`
- D `test_late_position_is_not_recorded_as_closed`, `test_dry_run_stop_before_first_listing_ends_the_hold`
- E `test_rollover_reopens_while_halted_when_close_all_is_off`
- F `test_reversal_in_dry_run_is_unchanged` 과 데모 회귀
- G `test_healthy_terminal_reports_every_item`, `test_account_kind_is_reported`, `test_symbol_differences_are_flagged`, `test_missing_symbol_lists_at_most_ten_similar_names`, `test_similar_names_uses_other_names_of_the_product`, `test_no_tradable_contract`, `test_error_code_after_failed_query_is_judged`, `test_query_kinds`, `test_unfinished_or_too_few_bars_are_flagged`
- H `test_watch_shows_how_answers_change_when_disconnected`, `test_no_watch_by_default`, `test_bad_watch_value_is_rejected`
- I `test_order_send_is_blocked_even_through_the_broker`, `test_notice_mentions_market_watch`. 점검을 끝까지 돌리는 모든 시험이 주문 0건과 계좌 번호·이름·잔고 미출력을 함께 확인
- J `test_one_broken_answer_does_not_stop_the_rest`(함수 9개 × 예외·None), `test_missing_package_and_failed_connection_explain_what_to_do`, `test_bad_login_variable_is_not_printed`
- K `test_own_config_is_preferred_and_live_without_phrase_is_accepted`, `test_bad_config_still_checks_terminal_and_account`, `test_shipped_example_config_is_readable`
- L `test_batch_file_format`

### 고친 기존 테스트 3건
`test_signal_only_evaluated_once_per_bar`, `test_server_side_close_detected`, `test_closed_by_server_row_has_key`. 진입 직후 포지션을 바로 지우고 다음 사이클에 "서버측 청산" 기록이나 새 진입을 기대했다. D 에 따라 이 경우는 60초를 기다리므로, 포지션이 목록에 한 번 보이는 사이클을 넣었다. 확인 문장은 그대로다.

### 그 밖의 확인 (스크래치 사본, 저장소에 넣지 않음)
- 테스트의 검출력: 결함 20종(엔진 15, 점검 5)을 하나씩 넣어 모두 테스트가 실패함.
- 무작위 시험: 실제 `MT5Broker` + 가짜 MT5, 150회 × 200사이클. 목록 지연 0~45초, 조회 실패, 진입·청산 거부, 월물 변경을 섞음. 주문 예외는 넣지 않음.

| | 진입 | 중복 보유 사이클 | 중복 청산 기록 | 안 풀린 보류 |
|---|---|---|---|---|
| 변경 전 | 11,454 | 16,871 | 3,862 | - |
| 변경 후 | 10,070 | 0 | 0 | 0 |

## 자동 검사
- tools/check.py 결과: 통과 (399건, 데모 115건 / 27건, 안전장치)
- 기준값 변경: 없음
- 변경 전후 데모: `--export` JSON 이 바이트까지 같고, 거래 기록 231행이 `time` 열을 빼고 같음

## 리스크에 영향이 있는 부분
- **신규 진입**: 보류 조건이 늘었다. 새 포지션이 바로 보이면 진입이 달라지는 경우는 롤오버 재진입 사이클뿐이다.
- **청산**: 보류가 막는 청산은 없다. 단, 목록에 없는 포지션은 닫을 수 없으므로 나타날 때까지 기다린다.
- **기록 지연**: 진입 뒤 한 번도 안 보인 채 서버에서 손절되면 기록과 알림이 60초 넘게 늦다.
- **60초 뒤에 늦게 나타나면** 다시 관리 대상이 되지만, 나중에 닫힐 때 청산 행이 하나 더 생긴다. 그 사이 새 봉 신호가 있으면 중복 진입할 수 있다. 지시서의 해제 조건에 따른 한계다.
- 주문 내용, 손절가, 수량, 설정 검증은 건드리지 않았다.

## 프로세스가 재시작되면 (코드 읽기로 판단)
보류 상태는 메모리에만 있다. 새 포지션이 목록에 나타나기 전에 재시작하면 최신 봉의 신호로 또 진입할 수 있다.

## 확인하지 못한 것
- 실제 MT5 에서의 점검 스크립트와 `check_mt5.bat` 실행. 가짜 모듈로만 확인했고 배치 파일은 형식만 봤다.
- 실제 MT5 의 목록 반영 지연 시간, 없는 종목 조회 때의 `last_error()`, 연결이 끊겼을 때의 응답. 점검 스크립트로 볼 것들이다.
- 주문 응답의 티켓이 포지션 티켓과 항상 같은지. 다르면 60초 뒤 "서버측 청산"이 잘못 기록되지만, 포지션이 보이므로 중복 진입은 없다(코드 읽기).

## 감독관에게
- **남은 중복 진입 경로**: 진입 주문이 예외로 끝났지만 실제로는 체결됐고 목록에도 늦게 보이면, 다음 새 봉에서 또 진입한다(일반 진입으로 재현). B 가 성공 응답으로 한정돼 고치지 않았다. 같은 보류를 예외에도 걸면 막을 수 있다. 응답이 없는 경우(`order_send` 가 None)도 `broker.py` 가 거부로 돌려주므로 같다(코드 읽기).
- 공통 규칙의 "실행해도 되는 것" 목록에 `check_mt5.py` 가 없다. 그래서 명령으로 실행하지 않고, 가짜 모듈을 넣어 함수로만 돌렸다. 목록에 넣을지 정해 달라.
