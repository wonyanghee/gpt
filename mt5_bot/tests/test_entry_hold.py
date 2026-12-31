"""진입 직후 새 포지션이 목록에 늦게 보일 때의 중복 진입 방지 (작업 20261230-03 의 A~F)."""
import csv

import pytest

from bot.broker import BrokerError, DryRunBroker, OrderResult, StopEvent
from bot.config import config_from_dict
from bot.engine import Engine
from bot.notify import TradeLog
from fakes import FakeStrategy, RecordingNotifier
from test_exit_retry import CFD, FUTURES, NEW, OLD, cfd_broker, closes, futures_broker, next_bar, opens, pos, said


def make(tmp_path, broker, strat, symbols=CFD, **risk):
    """(엔진, 시계). 시계는 clock[0] 을 바꿔 움직인다."""
    cfg = config_from_dict({
        "symbols": [{"strategies": ["trend"], "htf_timeframe": None, "lot": 1, **s} for s in symbols],
        "risk": risk,
    })
    clock = [0.0]
    engine = Engine(cfg, broker, RecordingNotifier(), TradeLog(tmp_path / "trades.csv", "TEST"),
                    strategies={s.key: {"trend": strat} for s in cfg.symbols}, clock=lambda: clock[0])
    return engine, clock


def lag(broker):
    """봇이 새로 연 포지션(티켓 101부터)이 목록에 안 보이게 한다. 돌려준 함수를 부르면 보인다."""
    real, hidden = broker.positions, [True]
    broker.positions = lambda magic: [p for p in real(magic) if not (hidden[0] and p.ticket > 100)]

    def show():
        hidden[0] = False
    return show


def run_for(engine, clock, seconds, each=lambda: None):
    """10초마다 한 사이클씩 돌린다 (봇의 기본 간격). 사이클 직전에 each() 를 부른다."""
    for _ in range(seconds // 10):
        clock[0] += 10
        each()
        try:
            engine.run_once()
        except BrokerError:
            pass  # 봇 실행 루프처럼 넘기고 계속


def rows(tmp_path):
    with (tmp_path / "trades.csv").open(encoding="utf-8-sig") as f:
        return [(r["action"], r["ticket"]) for r in csv.DictReader(f)]


# -- A. 롤오버 재진입 주문을 보낸 사이클 ---------------------------------------------------
@pytest.mark.parametrize("result", ["ok", "reject", "raise", "raise_filled"])
@pytest.mark.parametrize("signal", [1, -1])
def test_no_entry_in_the_cycle_that_sent_a_reopen_order(tmp_path, result, signal):
    broker = futures_broker(pos(symbol=OLD))
    lag(broker)
    real = broker.open_position

    def send(*args):
        if result in ("ok", "raise_filled"):
            res = real(*args)
            if result == "ok":
                return res
        else:
            broker.orders.append(("open", args[0], args[1]))
        if result == "reject":
            return OrderResult(False, message="rejected")
        raise BrokerError("응답 없음")

    broker.open_position = send
    engine, _ = make(tmp_path, broker, FakeStrategy(entry=signal), FUTURES)
    engine.run_once()
    assert closes(broker) == [1] and opens(broker) == [(NEW, 1)]
    engine.run_once()  # 같은 봉의 신호는 다음 사이클에도 되살리지 않는다
    assert opens(broker) == [(NEW, 1)]
    if result.startswith("raise"):
        assert said(engine, "결과를 알 수 없습니다")


def test_new_bar_right_after_rejected_reopen_is_held_then_resumes(tmp_path):
    broker = futures_broker(pos(symbol=OLD))
    broker.fail_open = True
    engine, clock = make(tmp_path, broker, FakeStrategy(entry=1), FUTURES)
    engine.run_once()
    broker.fail_open = False
    run_for(engine, clock, 70, lambda: next_bar(broker, NEW))
    assert opens(broker) == [(NEW, 1)]
    run_for(engine, clock, 10, lambda: next_bar(broker, NEW))
    assert opens(broker) == [(NEW, 1)] * 2 and len(broker.open_positions) == 1


def test_exit_signal_still_closes_the_position_reopened_in_the_same_cycle(tmp_path):
    broker = futures_broker(pos(symbol=OLD))
    engine, _ = make(tmp_path, broker, FakeStrategy(entry=-1, exit_long=True), FUTURES)
    engine.run_once()
    assert closes(broker) == [1, 101] and opens(broker) == [(NEW, 1)] and broker.open_positions == []


def test_error_before_the_reopen_order_is_not_swallowed(tmp_path):
    broker = futures_broker(pos(symbol=OLD))
    engine, _ = make(tmp_path, broker, FakeStrategy(), FUTURES)
    real = broker.get_tick
    broker.get_tick = lambda symbol: (_ for _ in ()).throw(BrokerError("호가 없음")) if symbol == NEW else real(symbol)
    engine.run_once()
    assert opens(broker) == [] and said(engine, "[NASDAQ] 오류: 호가 없음")


# -- B. 다음 사이클 이후의 보류 ------------------------------------------------------------
@pytest.mark.parametrize("how", ["entry", "reopen"])
def test_entry_is_held_until_the_new_position_is_listed(tmp_path, how):
    futures = how == "reopen"
    broker = futures_broker(pos(symbol=OLD)) if futures else cfd_broker()
    symbol = NEW if futures else "US100"
    show = lag(broker)
    engine, clock = make(tmp_path, broker, FakeStrategy(entry=1), FUTURES if futures else CFD)
    engine.run_once()
    run_for(engine, clock, 70, lambda: next_bar(broker, symbol))  # 처음 안 보인 때(10초)부터 정확히 60초까지는 보류
    assert opens(broker) == [(symbol, 1)]
    show()
    clock[0] = 1000
    next_bar(broker, symbol)
    engine.run_once()
    assert opens(broker) == [(symbol, 1)] and engine.unlisted == {} and not said(engine, "보류를 풉니다")


def test_hold_ends_after_timeout_with_one_alert(tmp_path):
    broker = cfd_broker()
    lag(broker)
    strat = FakeStrategy(entry=1)
    engine, clock = make(tmp_path, broker, strat)
    engine.run_once()
    strat.entry = 0
    run_for(engine, clock, 70)
    assert not said(engine, "보류를 풉니다")
    clock[0] += 0.1
    engine.run_once()
    assert len(said(engine, "보류를 풉니다")) == 1
    run_for(engine, clock, 200)
    assert len(said(engine, "보류를 풉니다")) == 1
    assert rows(tmp_path) == [("open", "101"), ("closed_by_server", "101")]
    strat.entry = 1
    next_bar(broker)
    engine.run_once()
    assert len(opens(broker)) == 2


def test_failed_position_queries_do_not_count_as_missing(tmp_path):
    broker = cfd_broker()
    show = lag(broker)
    engine, clock = make(tmp_path, broker, FakeStrategy(entry=1))
    engine.run_once()
    listed = broker.positions

    def fail(magic):
        raise BrokerError("포지션 조회 실패")

    broker.positions = fail
    for t in (10, 100, 500):
        clock[0] = t
        with pytest.raises(BrokerError):
            engine.run_once()
    broker.positions = listed
    clock[0] = 510
    next_bar(broker)
    engine.run_once()  # 성공한 조회에서는 처음 안 보임 → 아직 보류
    assert len(opens(broker)) == 1 and not said(engine, "보류를 풉니다")
    show()
    engine.run_once()
    assert engine.unlisted == {} and rows(tmp_path) == [("open", "101")]


def test_hold_applies_only_to_that_symbol(tmp_path):
    broker = cfd_broker()
    broker.set_symbol("XAUUSD")
    lag(broker)
    strat = FakeStrategy(entry=1)
    engine, _ = make(tmp_path, broker, strat, CFD + [{"key": "GOLD", "symbol": "XAUUSD"}])
    engine.strategies["GOLD"] = {"trend": FakeStrategy()}
    engine.run_once()
    engine.strategies["GOLD"] = {"trend": strat}
    next_bar(broker)
    next_bar(broker, "XAUUSD")
    engine.run_once()
    assert opens(broker) == [("US100", 1), ("XAUUSD", 1)]


def test_success_without_ticket_is_held_and_matched_by_symbol(tmp_path):
    broker = cfd_broker()
    show = lag(broker)
    real = broker.open_position

    def no_ticket(*args):
        res = real(*args)
        res.ticket = 0
        return res

    broker.open_position = no_ticket
    engine, _ = make(tmp_path, broker, FakeStrategy(entry=1))
    engine.run_once()
    next_bar(broker)
    engine.run_once()
    assert len(opens(broker)) == 1
    show()
    engine.run_once()
    assert engine.unlisted == {} and set(engine.known_positions) == {101}


# -- M. 결과가 확실하지 않은 진입 ------------------------------------------------------------
def answer(broker, result, filled):
    """진입 응답을 바꾼다: ok / no_ticket / reject / raise. filled 면 실제로는 체결된다."""
    real = broker.open_position

    def send(*args):
        if filled:
            res = real(*args)
        else:
            broker.orders.append(("open", args[0], args[1]))
            res = OrderResult(True, ticket=101, price=100.0, volume=args[2])
        if result == "raise":
            raise BrokerError("응답 없음")
        if result == "reject":
            return OrderResult(False, message="order_send 실패")
        if result == "no_ticket":
            res.ticket = 0
        return res

    broker.open_position = send


@pytest.mark.parametrize("result", ["reject", "raise"])
def test_unfilled_entry_is_held_for_60s_and_released_silently(tmp_path, result):
    broker = cfd_broker()
    real = broker.open_position
    answer(broker, result, filled=False)
    engine, clock = make(tmp_path, broker, FakeStrategy(entry=1))
    engine.run_once()
    broker.open_position = real
    before = list(engine.notifier.messages)
    run_for(engine, clock, 70, lambda: next_bar(broker))
    assert len(opens(broker)) == 1 and engine.notifier.messages == before
    assert not (tmp_path / "trades.csv").exists()
    run_for(engine, clock, 10, lambda: next_bar(broker))  # 풀린 뒤 새 봉의 진입은 정상
    assert len(opens(broker)) == 2 and rows(tmp_path) == [("open", "101")]


def test_released_hold_does_not_resend_the_failed_entry(tmp_path):
    broker = cfd_broker()
    broker.fail_open = True
    engine, clock = make(tmp_path, broker, FakeStrategy(entry=1))
    engine.run_once()
    run_for(engine, clock, 200)  # 같은 봉
    assert len(opens(broker)) == 1 and engine.unlisted == {}


@pytest.mark.parametrize("result", ["reject", "raise"])
def test_filled_entry_without_success_answer_is_managed_when_it_appears(tmp_path, result):
    broker = cfd_broker()
    show = lag(broker)
    answer(broker, result, filled=True)
    engine, clock = make(tmp_path, broker, FakeStrategy(entry=1))
    engine.run_once()
    run_for(engine, clock, 20, lambda: next_bar(broker))
    show()
    run_for(engine, clock, 20, lambda: next_bar(broker))
    assert len(opens(broker)) == 1 and set(engine.known_positions) == {101}
    broker.open_positions.clear()
    run_for(engine, clock, 20)
    assert rows(tmp_path) == [("closed_by_server", "101")]


def test_position_seen_only_in_the_middle_of_a_cycle_is_still_recorded_when_closed(tmp_path):
    broker = cfd_broker()
    answer(broker, "raise", filled=True)
    engine, clock = make(tmp_path, broker, FakeStrategy(entry=1))
    real, calls = broker.positions, []
    broker.positions = lambda magic: calls.append(1) or (real(magic) if len(calls) == 4 else [])
    engine.run_once()  # 조회 2번
    run_for(engine, clock, 10)  # 3번째에는 안 보이고 4번째(진입 판단용)에만 보임
    assert engine.unlisted == {}
    run_for(engine, clock, 20)
    assert rows(tmp_path) == [("closed_by_server", "101")]


def test_very_late_position_of_an_earlier_entry_is_not_taken_for_the_new_one(tmp_path):
    broker = cfd_broker()
    show = lag(broker)
    engine, clock = make(tmp_path, broker, FakeStrategy(entry=1))
    engine.run_once()
    run_for(engine, clock, 80)  # 101 의 보류가 풀림
    answer(broker, "raise", filled=False)
    run_for(engine, clock, 10, lambda: next_bar(broker))
    show()  # 뒤늦게 나타난 것은 응답으로 이미 아는 101
    run_for(engine, clock, 10)
    assert "NASDAQ" in engine.unlisted and set(engine.known_positions) == {101}


# -- N. 연달아 성공한 조회만 센다 ------------------------------------------------------------
@pytest.mark.parametrize("skipped_cycle", [False, True])  # 조회 실패 / 재접속 실패로 run_once 자체를 못 부름
@pytest.mark.parametrize("fails", [6, 10])
@pytest.mark.parametrize("ok_before", [1, 5])
def test_outage_restarts_the_60_seconds(tmp_path, skipped_cycle, fails, ok_before):
    broker = cfd_broker()
    show = lag(broker)
    engine, clock = make(tmp_path, broker, FakeStrategy(entry=1))
    engine.run_once()
    run_for(engine, clock, 10 * ok_before)
    listed = broker.positions

    def fail(magic):
        raise BrokerError("포지션 조회 실패")

    if skipped_cycle:
        clock[0] += 10 * fails
    else:
        broker.positions = fail
        run_for(engine, clock, 10 * fails)
        broker.positions = listed
    run_for(engine, clock, 60, lambda: next_bar(broker))  # 회복된 첫 조회부터 다시 60초
    assert len(opens(broker)) == 1 and rows(tmp_path) == [("open", "101")]
    show()
    run_for(engine, clock, 20, lambda: next_bar(broker))
    assert len(broker.open_positions) == 1 and rows(tmp_path) == [("open", "101")]


def test_mid_cycle_query_failure_also_restarts_the_60_seconds(tmp_path):
    broker = cfd_broker()
    lag(broker)
    engine, clock = make(tmp_path, broker, FakeStrategy(entry=1))
    engine.run_once()
    run_for(engine, clock, 60)
    listed, calls = broker.positions, []

    def second_fails(magic):
        calls.append(1)
        if len(calls) == 2:
            raise BrokerError("포지션 조회 실패")
        return listed(magic)

    broker.positions = second_fails
    run_for(engine, clock, 70)
    assert engine.unlisted and rows(tmp_path) == [("open", "101")]


def test_hold_ends_with_a_long_poll_interval(tmp_path):
    broker = cfd_broker()
    broker.fail_open = True
    engine, clock = make(tmp_path, broker, FakeStrategy(entry=1))
    engine.cfg.poll_seconds = 120
    for _ in range(3):
        engine.run_once()
        clock[0] += 121
    assert engine.unlisted == {}


# -- O. 티켓을 모르는 진입의 반대 신호 ---------------------------------------------------------
@pytest.mark.parametrize("result", ["ok", "no_ticket", "reject", "raise"])
def test_exit_signal_during_hold_is_kept_for_every_answer(tmp_path, result):
    broker, strat = cfd_broker(), FakeStrategy(entry=1)
    show = lag(broker)
    answer(broker, result, filled=True)
    engine, clock = make(tmp_path, broker, strat)
    engine.run_once()
    strat.entry, strat.exit_long = -1, True
    run_for(engine, clock, 10, lambda: next_bar(broker))
    strat.entry, strat.exit_long = 0, False  # 신호는 한 봉에서만
    run_for(engine, clock, 10, lambda: next_bar(broker))
    assert closes(broker) == []
    show()
    broker.fail_close[101] = "reject"
    run_for(engine, clock, 10)
    broker.fail_close.clear()
    run_for(engine, clock, 20)
    assert closes(broker) == [101, 101] and broker.open_positions == [] and len(opens(broker)) == 1


@pytest.mark.parametrize("other", [
    pos(150, direction=-1), pos(150, symbol="XAUUSD"), pos(50),
], ids=["direction", "symbol", "seen_before"])
def test_unknown_ticket_is_not_linked_to_another_position(tmp_path, other):
    broker, strat = cfd_broker(), FakeStrategy()
    broker.set_symbol("XAUUSD")
    engine, clock = make(tmp_path, broker, strat)
    if other.ticket == 50:  # 주문 전에 목록에 있던 티켓
        broker.open_positions.append(other)
        engine.run_once()
        broker.open_positions.clear()
        next_bar(broker)
    answer(broker, "raise", filled=False)
    strat.entry = 1
    run_for(engine, clock, 10)
    strat.entry, strat.exit_long = 0, True
    run_for(engine, clock, 10, lambda: next_bar(broker))
    strat.exit_long = False
    broker.open_positions.append(other)
    run_for(engine, clock, 20)
    assert closes(broker) == [] and engine.pending_exits == {} and "NASDAQ" in engine.unlisted


# -- P. 다음 진입의 60초 ------------------------------------------------------------------
def test_next_hold_counts_from_the_beginning(tmp_path):
    broker, strat = cfd_broker(), FakeStrategy(entry=1)
    show = lag(broker)
    engine, clock = make(tmp_path, broker, strat)
    engine.run_once()
    run_for(engine, clock, 50)
    show()
    run_for(engine, clock, 10)
    broker.open_positions.clear()
    lag(broker)
    run_for(engine, clock, 10, lambda: next_bar(broker))  # 두 번째 진입
    assert len(opens(broker)) == 2
    run_for(engine, clock, 70, lambda: next_bar(broker))
    assert len(opens(broker)) == 2 and "NASDAQ" in engine.unlisted


# -- M~O 조합 --------------------------------------------------------------------------
@pytest.mark.parametrize("fail_at", [None, 1, 2, 3])
@pytest.mark.parametrize("delay", [0, 25, 55])
@pytest.mark.parametrize("filled", [True, False])
@pytest.mark.parametrize("result", ["ok", "no_ticket", "reject", "raise"])
@pytest.mark.parametrize("how", ["entry", "reopen"])
def test_no_duplicate_and_no_lost_exit(tmp_path, how, result, filled, delay, fail_at):
    futures = how == "reopen"
    symbol = NEW if futures else "US100"
    broker, strat = (futures_broker(pos(symbol=OLD)) if futures else cfd_broker()), FakeStrategy(entry=1)
    listed, cycle_no = broker.positions, [0]
    engine, clock = make(tmp_path, broker, strat, FUTURES if futures else CFD)

    def positions(magic):
        if fail_at and fail_at <= cycle_no[0] < fail_at + 7:  # 70초 동안 조회 실패
            raise BrokerError("포지션 조회 실패")
        return [p for p in listed(magic) if p.ticket < 100 or clock[0] >= delay]

    broker.positions = positions
    answer(broker, result, filled)
    engine.run_once()

    def new_bar():
        cycle_no[0] += 1
        next_bar(broker, symbol)

    run_for(engine, clock, 60, new_bar)
    assert len(opens(broker)) == 1
    broker.open_position = lambda *a: pytest.fail("보류 중이거나 보유 중인데 진입함") if filled else OrderResult(False)
    run_for(engine, clock, 60, new_bar)
    strat.entry, strat.exit_long = 0, True
    run_for(engine, clock, 10, new_bar)
    strat.exit_long = False
    run_for(engine, clock, 30, new_bar)
    assert broker.open_positions == []


# -- C. 보류는 청산을 막지 않는다 ------------------------------------------------------------
def test_exit_signal_while_unlisted_closes_as_soon_as_it_appears(tmp_path):
    broker, strat = cfd_broker(), FakeStrategy(entry=1)
    show = lag(broker)
    engine, _ = make(tmp_path, broker, strat)
    engine.run_once()
    strat.entry, strat.exit_long = -1, True
    next_bar(broker)
    engine.run_once()  # 아직 안 보여 닫을 수 없다. 반대 진입도 하지 않는다
    assert closes(broker) == [] and len(opens(broker)) == 1
    strat.entry, strat.exit_long = 0, False
    show()
    engine.run_once()
    assert closes(broker) == [101] and broker.open_positions == []


def test_exit_retry_of_other_position_runs_during_hold(tmp_path):
    broker, strat = cfd_broker(), FakeStrategy(entry=1)
    lag(broker)
    engine, _ = make(tmp_path, broker, strat)
    engine.run_once()
    held = pos(1)
    broker.open_positions.append(held)
    broker.fail_close[1] = "reject"
    strat.entry, strat.exit_long = 0, True
    next_bar(broker)
    engine.run_once()
    broker.fail_close.clear()
    engine.run_once()
    assert closes(broker) == [1, 1]


def test_rollover_close_runs_during_hold_but_reopen_does_not(tmp_path):
    broker = futures_broker()
    lag(broker)
    engine, _ = make(tmp_path, broker, FakeStrategy(entry=1), FUTURES)
    engine.run_once()  # 새 월물 진입, 목록에 아직 없음
    broker.open_positions.append(pos(1, OLD))
    engine.run_once()
    assert closes(broker) == [1] and opens(broker) == [(NEW, 1)]
    assert said(engine, "확인하기 전이라")


def test_daily_limit_liquidation_runs_during_hold(tmp_path):
    broker = cfd_broker()
    show = lag(broker)
    engine, _ = make(tmp_path, broker, FakeStrategy(entry=1), close_all_on_daily_limit=True)
    engine.run_once()
    broker.open_positions.append(pos(1))
    broker.pnl = -350.0
    engine.run_once()
    assert closes(broker) == [1]
    show()
    engine.run_once()
    assert closes(broker) == [1, 101] and broker.open_positions == []


# -- D. 거래 기록 -----------------------------------------------------------------------
def test_late_position_is_not_recorded_as_closed(tmp_path):
    broker, strat = cfd_broker(), FakeStrategy(entry=1)
    show = lag(broker)
    engine, clock = make(tmp_path, broker, strat)
    engine.run_once()
    for t in (10, 20, 60):
        clock[0] = t
        engine.run_once()
    show()
    engine.run_once()
    assert rows(tmp_path) == [("open", "101")]
    broker.open_positions.clear()  # 한 번 보인 뒤 사라지면 바로 서버측 청산
    engine.run_once()
    engine.run_once()
    assert rows(tmp_path) == [("open", "101"), ("closed_by_server", "101")]


def test_dry_run_stop_before_first_listing_ends_the_hold(tmp_path):
    broker, strat = cfd_broker(), FakeStrategy(entry=1)
    engine, clock = make(tmp_path, broker, strat)
    lag(broker)
    engine.run_once()
    stopped = broker.open_positions.pop()
    broker.check_stops = lambda: [StopEvent(stopped, 97.0, -3.0)]
    engine.run_once()
    broker.check_stops = lambda: []
    assert engine.unlisted == {}
    run_for(engine, clock, 200)
    assert rows(tmp_path) == [("open", "101"), ("stop", "101")]
    next_bar(broker)
    engine.run_once()
    assert len(opens(broker)) == 2


# -- E. 한도 정지 중 롤오버 재진입 (앞 작업 문제 9) -----------------------------------------------
def test_rollover_reopens_while_halted_when_close_all_is_off(tmp_path):
    broker = futures_broker(pos(symbol=OLD))
    broker.pnl = -350.0
    engine, _ = make(tmp_path, broker, FakeStrategy(entry=1), FUTURES, close_all_on_daily_limit=False)
    engine.run_once()
    assert engine.risk.halted_day is not None
    assert closes(broker) == [1] and opens(broker) == [(NEW, 1)]


# -- F. 정상 상황 ------------------------------------------------------------------------
def test_reversal_in_dry_run_is_unchanged(tmp_path):
    market = cfd_broker()
    broker = DryRunBroker(market, tmp_path / "state.json", 10000.0)
    broker.connect()
    strat = FakeStrategy(entry=1)
    engine, _ = make(tmp_path, broker, strat)
    engine.run_once()
    strat.entry, strat.exit_long = -1, True
    next_bar(market)
    engine.run_once()  # 같은 사이클에 청산하고 반대로 진입
    assert [p.direction for p in broker.positions(240001)] == [-1]
    assert rows(tmp_path) == [("open", "1"), ("close", "1"), ("open", "2")]
