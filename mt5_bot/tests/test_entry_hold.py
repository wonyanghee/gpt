"""진입 직후 새 포지션이 목록에 늦게 보일 때의 중복 진입 방지 (작업 20261230-03 의 A~F)."""
import csv

import pytest

from bot.broker import BrokerError, DryRunBroker, OrderResult, StopEvent
from bot.config import config_from_dict
from bot.engine import APPEAR_TIMEOUT, Engine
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


def test_entry_resumes_on_next_bar_after_rejected_reopen(tmp_path):
    broker = futures_broker(pos(symbol=OLD))
    broker.fail_open = True
    engine, _ = make(tmp_path, broker, FakeStrategy(entry=1), FUTURES)
    engine.run_once()
    broker.fail_open = False
    next_bar(broker, NEW)
    engine.run_once()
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
    for t in (10, 30, 70):  # 처음 안 보인 때(10초)부터 정확히 60초까지는 보류
        clock[0] = t
        next_bar(broker, symbol)
        engine.run_once()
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
    for t in (10, 10 + APPEAR_TIMEOUT, 10.1 + APPEAR_TIMEOUT, 200, 300):
        clock[0] = t
        engine.run_once()
        assert len(said(engine, "보류를 풉니다")) == (t > 10 + APPEAR_TIMEOUT)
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


@pytest.mark.parametrize("ok", [False, None])
def test_failed_entry_does_not_start_a_hold(tmp_path, ok):
    broker = cfd_broker()
    broker.fail_open = True
    if ok is None:
        broker.open_position = lambda *a: (_ for _ in ()).throw(BrokerError("응답 없음"))
    engine, _ = make(tmp_path, broker, FakeStrategy(entry=1))
    engine.run_once()
    assert engine.unlisted == {}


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
    for t in (100, 200):
        clock[0] = t
        engine.run_once()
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
