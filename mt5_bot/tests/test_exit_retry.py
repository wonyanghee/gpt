"""청산 재시도, 무효 손절가 차단, 롤오버 중복 보유 방지, 일일 한도 전량청산 재시도."""
import csv
import math
from datetime import date

import pytest

from bot.backtest import run_backtest
from bot.broker import BrokerError, Position
from bot.config import config_from_dict
from bot.engine import Engine, stop_price
from bot.notify import TelegramNotifier, TradeLog
from fakes import FakeBroker, FakeStrategy, RecordingNotifier, make_bars
from test_backtest import ScriptedStrategy, frame, symbol_cfg

FAILS = ["reject", "raise"]
CFD = [{"key": "NASDAQ", "symbol": "US100"}]
FUTURES = [{"key": "NASDAQ", "type": "futures", "root": "MNQ"}]
OLD, NEW = "MNQZ26", "MNQH27"


def make_engine(tmp_path, broker, strat=None, symbols=CFD, notifier=None, **risk):
    cfg = config_from_dict({
        "symbols": [{"strategies": ["trend"], "htf_timeframe": None, "lot": 1, **s} for s in symbols],
        "risk": risk,
    })
    return Engine(cfg, broker, notifier or RecordingNotifier(), TradeLog(tmp_path / "trades.csv", "TEST"),
                  strategies={s.key: {"trend": strat or FakeStrategy()} for s in cfg.symbols})


def pos(ticket=1, symbol="US100", direction=1, volume=1):
    return Position(ticket, symbol, direction, volume, 100.0, 100.0 - 10 * direction, 0.0, "trend")


def cfd_broker(*positions):
    broker = FakeBroker()
    broker.set_symbol("US100")
    broker.open_positions += positions
    return broker


def futures_broker(*positions):
    broker = FakeBroker()
    broker.set_symbol(OLD)
    broker.set_symbol(NEW)
    broker.active["NASDAQ"] = NEW
    broker.open_positions += positions
    return broker


def next_bar(broker, symbol="US100"):
    broker.rates[symbol] = make_bars(len(broker.rates[symbol]) + 1)


def closes(broker):
    return [o[2] for o in broker.orders if o[0] == "close"]


def opens(broker):
    return [(o[1], o[2]) for o in broker.orders if o[0] == "open"]


def said(engine, text):
    return [m for m in engine.notifier.messages if text in m]


# -- A. 반대 신호 청산 재시도 -------------------------------------------------------
@pytest.mark.parametrize("fail", FAILS)
def test_exit_is_retried_every_cycle_until_done(tmp_path, fail):
    broker, strat = cfd_broker(pos()), FakeStrategy(entry=-1, exit_long=True)
    broker.fail_close[1] = fail
    engine = make_engine(tmp_path, broker, strat)
    engine.run_once()
    engine.run_once()  # 같은 봉
    strat.entry, strat.exit_long = 0, False  # 새 봉에서 신호가 사라짐
    next_bar(broker)
    engine.run_once()
    assert closes(broker) == [1, 1, 1] and opens(broker) == []
    assert said(engine, "청산 실패")
    broker.fail_close.clear()
    engine.run_once()
    assert closes(broker) == [1] * 4 and broker.open_positions == []
    engine.run_once()  # 끝났으면 더 시도하지 않는다
    assert closes(broker) == [1] * 4


@pytest.mark.parametrize("fail", FAILS)
def test_no_entry_from_old_bar_after_late_exit(tmp_path, fail):
    broker, strat = cfd_broker(pos()), FakeStrategy(entry=-1, exit_long=True)
    broker.fail_close[1] = fail
    engine = make_engine(tmp_path, broker, strat)
    engine.run_once()
    next_bar(broker)
    engine.run_once()  # 새 봉의 진입 신호도 청산 전에는 보류
    assert opens(broker) == []
    broker.fail_close.clear()
    engine.run_once()  # 늦게 청산. 이미 판단한 봉의 신호로는 진입하지 않음
    engine.run_once()
    assert broker.open_positions == [] and opens(broker) == []
    next_bar(broker)
    engine.run_once()
    assert opens(broker) == [("US100", -1)]


def test_new_bar_signal_is_used_when_retry_succeeds_on_it(tmp_path):
    broker, strat = cfd_broker(pos()), FakeStrategy(entry=-1, exit_long=True)
    broker.fail_close[1] = "reject"
    engine = make_engine(tmp_path, broker, strat)
    engine.run_once()
    broker.fail_close.clear()
    next_bar(broker)
    engine.run_once()
    assert [o[0] for o in broker.orders] == ["close", "close", "open"]
    assert [p.direction for p in broker.open_positions] == [-1]


def test_retry_ends_when_position_is_gone_and_new_position_is_untouched(tmp_path):
    broker, strat = cfd_broker(pos()), FakeStrategy(exit_long=True)
    broker.fail_close[1] = "raise"
    engine = make_engine(tmp_path, broker, strat)
    engine.run_once()
    broker.open_positions[:] = [pos(ticket=2)]  # 서버 손절 뒤 다른 포지션
    strat.exit_long = False
    engine.run_once()
    next_bar(broker)
    engine.run_once()
    assert closes(broker) == [1] and [p.ticket for p in broker.open_positions] == [2]


def test_exit_retry_survives_quote_failures_and_empty_position_query(tmp_path):
    broker, strat = cfd_broker(pos()), FakeStrategy(exit_long=True)
    broker.fail_close[1] = "reject"
    engine = make_engine(tmp_path, broker, strat)
    engine.run_once()
    held, broker.open_positions = broker.open_positions, []  # 조회가 잠깐 빔
    engine.run_once()
    broker.open_positions = held
    broker.fail_close.clear()

    def fail(*a):
        raise BrokerError("조회 실패")

    broker.daily_pnl = broker.get_rates = broker.resolve_symbol = fail
    with pytest.raises(BrokerError):
        engine.run_once()
    assert closes(broker) == [1, 1] and broker.open_positions == []


def test_partial_close_is_not_treated_as_done(tmp_path):
    broker, strat = cfd_broker(pos(volume=3)), FakeStrategy(entry=-1, exit_long=True)
    broker.fail_close[1] = 1
    engine = make_engine(tmp_path, broker, strat)
    engine.run_once()
    assert opens(broker) == [] and broker.open_positions[0].volume == 2
    broker.fail_close.clear()
    engine.run_once()
    assert broker.open_positions == [] and opens(broker) == []
    with (tmp_path / "trades.csv").open(encoding="utf-8-sig") as f:
        assert [float(r["volume"]) for r in csv.DictReader(f)] == [1, 2]


@pytest.mark.parametrize("fail", FAILS)
def test_failed_exit_does_not_block_other_symbol(tmp_path, fail):
    broker, strat = cfd_broker(pos()), FakeStrategy(entry=-1, exit_long=True)
    broker.set_symbol("XAUUSD")
    broker.fail_close[1] = fail
    engine = make_engine(tmp_path, broker, strat, CFD + [{"key": "GOLD", "symbol": "XAUUSD"}])
    engine.run_once()
    assert opens(broker) == [("XAUUSD", -1)]


@pytest.mark.parametrize("other", [pos(1, direction=-1), pos(1, symbol="XAUUSD")])
def test_same_ticket_with_other_direction_or_symbol_is_not_closed(tmp_path, other):
    broker, strat = cfd_broker(pos(1)), FakeStrategy(exit_long=True)
    broker.set_symbol("XAUUSD")
    broker.fail_close[1] = "reject"
    engine = make_engine(tmp_path, broker, strat)
    engine.run_once()
    broker.fail_close.clear()
    strat.exit_long = False
    broker.open_positions[:] = [other]
    engine.run_once()
    next_bar(broker)
    engine.run_once()
    assert closes(broker) == [1] and broker.open_positions == [other]


# -- B. 무효 손절가 -----------------------------------------------------------------
BAD_ATR = [math.nan, math.inf, -math.inf, 0.0, -1.0]


@pytest.mark.parametrize("atr", BAD_ATR)
@pytest.mark.parametrize("direction", [1, -1])
def test_invalid_atr_blocks_entry_and_notifies(tmp_path, atr, direction):
    broker = cfd_broker()
    engine = make_engine(tmp_path, broker, FakeStrategy(entry=direction, atr=atr))
    engine.run_once()
    assert broker.orders == [] and said(engine, "진입 보류")


def test_non_positive_stop_blocks_entry(tmp_path):
    broker = cfd_broker()
    engine = make_engine(tmp_path, broker, FakeStrategy(entry=1, atr=50.0))  # 100.2 - 150 < 0
    engine.run_once()
    assert broker.orders == [] and said(engine, "유효한 손절가")


def test_stop_price_boundaries():
    assert stop_price(100, 1, 1, 3) == 97 and stop_price(100, -1, 1, 3) == 103
    assert stop_price(90, 1, 30, 3) is None  # 정확히 0
    assert stop_price(1e17, 1, 1, 3) is None and stop_price(1e17, -1, 1, 3) is None  # 진입가와 같아짐
    assert stop_price(math.nan, 1, 1, 3) is None


@pytest.mark.parametrize("bars", ["short", "flat", "error"])
def test_rollover_without_valid_stop_closes_only(tmp_path, bars):
    broker = futures_broker(pos(symbol=OLD))
    if bars == "short":
        broker.rates[NEW] = make_bars(3)  # 전략 준비 봉 수(5)보다도 적음
    elif bars == "flat":
        broker.rates[NEW] = make_bars(100).assign(high=100.0, low=100.0)  # ATR 0
    else:
        del broker.rates[NEW]
    engine = make_engine(tmp_path, broker, symbols=FUTURES)
    engine.run_once()
    engine.run_once()
    assert closes(broker) == [1] and opens(broker) == [] and broker.open_positions == []
    assert said(engine, "손절가를 계산할 수 없")


@pytest.mark.parametrize("atr", BAD_ATR)
def test_backtest_skips_invalid_atr(atr):
    df = frame([100] * 5)
    res = run_backtest(df, symbol_cfg(), {"s": ScriptedStrategy(entries={0: 1, 2: -1}, atr=atr)}, sl_atr_mult=3)
    assert res.stats["거래수"] == 0


def test_backtest_skips_non_positive_stop():
    df = frame([100] * 5)
    res = run_backtest(df, symbol_cfg(), {"s": ScriptedStrategy(entries={0: 1}, atr=50.0)}, sl_atr_mult=3)
    assert res.stats["거래수"] == 0


# -- C. 롤오버 중복 보유 -------------------------------------------------------------
@pytest.mark.parametrize("fail", [*FAILS, 1])
def test_no_new_contract_while_old_one_remains(tmp_path, fail):
    broker, strat = futures_broker(pos(symbol=OLD, volume=3)), FakeStrategy(entry=1)
    broker.fail_close[1] = fail
    engine = make_engine(tmp_path, broker, strat, FUTURES)
    engine.run_once()
    engine.run_once()
    assert closes(broker) == [1, 1] and opens(broker) == []
    broker.fail_close.clear()
    engine.run_once()  # 청산되면 재진입은 한 번만, 신규 신호로 겹치지 않음
    engine.run_once()
    assert closes(broker) == [1, 1, 1] and opens(broker) == [(NEW, 1)]


@pytest.mark.parametrize("fail", FAILS)
def test_one_remaining_old_position_blocks_reopen_of_the_other(tmp_path, fail):
    broker = futures_broker(pos(1, OLD), pos(2, OLD))
    broker.fail_close[2] = fail
    engine = make_engine(tmp_path, broker, FakeStrategy(entry=1), FUTURES)
    engine.run_once()
    assert closes(broker) == [1, 2] and opens(broker) == []
    assert said(engine, "이전 월물 포지션이 있어")


@pytest.mark.parametrize("fail", [None, *FAILS])
def test_no_reopen_when_new_contract_is_already_held(tmp_path, fail):
    broker = futures_broker(pos(1, OLD), pos(2, NEW))
    broker.fail_close[1] = fail
    engine = make_engine(tmp_path, broker, FakeStrategy(entry=1), FUTURES)
    engine.run_once()
    broker.fail_close.clear()
    engine.run_once()
    engine.run_once()
    assert opens(broker) == [] and [p.ticket for p in broker.open_positions] == [2]
    assert said(engine, "새 월물 포지션이 있어")


def test_several_old_positions_reopen_only_one(tmp_path):
    broker = futures_broker(pos(1, OLD, volume=2), pos(2, OLD))
    engine = make_engine(tmp_path, broker, FakeStrategy(entry=1), FUTURES)
    engine.run_once()
    engine.run_once()
    assert closes(broker) == [1, 2] and opens(broker) == [(NEW, 1)]
    assert [p.volume for p in broker.open_positions] == [2] and said(engine, "1개만")


def test_old_contract_with_exit_signal_is_not_reopened(tmp_path):
    broker, strat = futures_broker(pos(symbol=OLD)), FakeStrategy(exit_long=True)
    broker.fail_close[1] = "reject"
    engine = make_engine(tmp_path, broker, strat, FUTURES)
    engine.run_once()
    broker.fail_close.clear()
    engine.run_once()
    assert broker.open_positions == [] and opens(broker) == []


@pytest.mark.parametrize("fail_open", [True, False])
def test_rollover_reopen_is_not_retried(tmp_path, fail_open):
    broker = futures_broker(pos(symbol=OLD))
    broker.fail_open = fail_open
    engine = make_engine(tmp_path, broker, symbols=FUTURES)
    engine.run_once()
    engine.run_once()
    assert opens(broker) == [(NEW, 1)]


# -- D. 일일 한도 전량청산 -------------------------------------------------------------
@pytest.mark.parametrize("fail", FAILS)
def test_daily_limit_liquidation_is_retried(tmp_path, fail):
    broker = cfd_broker(pos(1), pos(2))
    broker.fail_close[1] = fail
    engine = make_engine(tmp_path, broker, FakeStrategy(entry=1), close_all_on_daily_limit=True)
    broker.pnl = -350.0
    engine.run_once()
    assert [p.ticket for p in broker.open_positions] == [1]
    broker.pnl = 0.0  # 손익이 회복돼도 그날은 계속 청산
    engine.run_once()
    broker.fail_close.clear()
    engine.run_once()
    engine.run_once()
    assert closes(broker) == [1, 2, 1, 1] and broker.open_positions == [] and opens(broker) == []
    assert len(said(engine, "일일 최대손실 도달")) == 1


@pytest.mark.parametrize("fail", FAILS)
def test_liquidation_failure_does_not_stop_the_cycle(tmp_path, fail):
    broker = cfd_broker(pos())
    broker.fail_close[1] = fail
    engine = make_engine(tmp_path, broker, close_all_on_daily_limit=True)
    broker.pnl = -350.0
    engine.run_once()
    assert "NASDAQ" in engine.last_bar  # 종목 처리까지 진행


def test_liquidation_blocks_rollover_reopen(tmp_path):
    broker = futures_broker(pos(symbol=OLD))
    broker.fail_close[1] = "reject"
    engine = make_engine(tmp_path, broker, symbols=FUTURES, close_all_on_daily_limit=True)
    broker.pnl = -350.0
    engine.run_once()
    broker.fail_close.clear()
    engine.run_once()
    assert broker.open_positions == [] and opens(broker) == []


def test_liquidation_stops_on_the_next_day(tmp_path):
    broker = cfd_broker(pos())
    broker.fail_close[1] = "reject"
    engine = make_engine(tmp_path, broker, close_all_on_daily_limit=True)
    broker.pnl = -350.0
    engine.run_once()
    broker.day, broker.pnl = date(2026, 1, 6), 0.0
    engine.run_once()
    assert closes(broker) == [1]


def test_daily_limit_default_keeps_positions(tmp_path):
    broker = cfd_broker(pos())
    engine = make_engine(tmp_path, broker, FakeStrategy(entry=1))
    broker.pnl = -350.0
    engine.run_once()
    engine.run_once()
    assert broker.orders == [] and len(broker.open_positions) == 1


# -- E. 알림 ----------------------------------------------------------------------
@pytest.mark.parametrize("fail", FAILS)
def test_repeated_failure_alert_is_deduplicated(tmp_path, monkeypatch, fail):
    sent, clock = [], [1000.0]
    monkeypatch.setattr("bot.notify.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("bot.notify.urllib.request.Request", lambda url, data, headers: data)

    class Response:
        def read(self):
            return b""

    monkeypatch.setattr("bot.notify.urllib.request.urlopen",
                        lambda req, timeout: sent.append(req) or Response())
    broker = cfd_broker(pos())
    broker.fail_close[1] = fail
    engine = make_engine(tmp_path, broker, notifier=TelegramNotifier("x", "x"), close_all_on_daily_limit=True)
    broker.pnl = -350.0
    for _ in range(5):
        engine.run_once()
        clock[0] += 100
    assert len(closes(broker)) == 5 and len(sent) == 2  # 한도 도달 1건 + 청산 실패 1건
    clock[0] += 200
    engine.run_once()
    assert len(sent) == 3  # 10분이 지나면 실패 알림만 다시


# -- 포지션 조회가 잠깐 빈 목록을 돌려줘 앞 단계의 청산을 건너뛴 경우 -------------------------
@pytest.mark.parametrize("case, empty_calls", [("daily_limit", 1), ("exit_signal", 1)])
def test_rollover_does_not_reopen_what_should_only_be_closed(tmp_path, case, empty_calls):
    broker, strat = futures_broker(pos(symbol=OLD)), FakeStrategy(exit_long=case == "exit_signal")
    broker.fail_close[1] = "reject"
    engine = make_engine(tmp_path, broker, strat, FUTURES, close_all_on_daily_limit=True)
    if case == "daily_limit":
        broker.pnl = -350.0
    engine.run_once()
    broker.fail_close.clear()
    real, calls = broker.positions, []

    def flaky(magic):
        calls.append(1)
        return [] if len(calls) <= empty_calls else real(magic)

    broker.positions = flaky
    engine.run_once()
    assert closes(broker) == [1, 1] and broker.open_positions == [] and opens(broker) == []


# -- ATR 이 무효인 전략은 건너뛰고 다음 전략을 본다 (라이브 = 백테스트) ---------------------------
@pytest.mark.parametrize("atr", BAD_ATR)
def test_next_strategy_is_used_when_first_has_invalid_atr(tmp_path, atr):
    broker = cfd_broker()
    engine = make_engine(tmp_path, broker, symbols=[{**CFD[0], "strategies": ["trend", "breakout"]}])
    engine.strategies["NASDAQ"] = {"trend": FakeStrategy(entry=1, atr=atr), "breakout": FakeStrategy(entry=-1)}
    engine.run_once()
    assert opens(broker) == [("US100", -1)]
    res = run_backtest(frame([100] * 5), symbol_cfg(), {
        "trend": ScriptedStrategy(entries={0: 1}, atr=atr), "breakout": ScriptedStrategy(entries={0: -1})}, sl_atr_mult=3)
    assert list(res.trades["strategy"]) == ["breakout"]
