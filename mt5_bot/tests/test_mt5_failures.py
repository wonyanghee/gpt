"""실제 MT5Broker + 가짜 MetaTrader5: 조회 실패를 '없음'으로 보지 않는지, 반올림된 손절가 확인."""
import csv
import sys
from types import SimpleNamespace as NS

import pytest

from bot.broker import BrokerError, MT5Broker
from bot.config import config_from_dict
from bot.engine import Engine
from bot.notify import TradeLog
from fake_mt5 import FakeMT5
from fakes import FakeStrategy, RecordingNotifier

MAGIC = 240001
OLD, NEW = "MNQZ26", "MNQH27"
CFD = {"key": "NASDAQ", "symbol": "US100"}
FUTURES = {"key": "NASDAQ", "type": "futures", "root": "MNQ"}


@pytest.fixture
def connect(monkeypatch):
    def _connect(mt5):
        monkeypatch.setitem(sys.modules, "MetaTrader5", mt5)
        return MT5Broker()
    return _connect


def make_engine(tmp_path, broker, strat, symbol, **risk):
    cfg = config_from_dict({"symbols": [{"strategies": ["trend"], "htf_timeframe": None, "lot": 1, **symbol}],
                            "risk": risk})
    return Engine(cfg, broker, RecordingNotifier(), TradeLog(tmp_path / "trades.csv", "TEST"),
                  strategies={"NASDAQ": {"trend": strat}})


def cycle(engine):
    """run_bot 처럼 사이클 오류를 넘기고 계속한다. 끝까지 돌았으면 True."""
    try:
        engine.run_once()
        return True
    except BrokerError:
        return False


def actions(tmp_path):
    path = tmp_path / "trades.csv"
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig") as f:
        return [r["action"] for r in csv.DictReader(f)]


# -- G. 포지션 조회 실패 --------------------------------------------------------------
def test_positions_failure_raises_and_empty_is_empty(connect):
    mt5 = FakeMT5("US100")
    broker = connect(mt5)
    assert broker.positions(MAGIC) == []
    mt5.none_when_empty = True  # None 이어도 오류 코드가 성공이면 포지션 없음
    assert broker.positions(MAGIC) == []
    mt5.fail_positions = lambda call: True
    with pytest.raises(BrokerError, match="포지션 조회 실패"):
        broker.positions(MAGIC)


@pytest.mark.parametrize("none_when_empty", [False, True])
def test_entry_works_when_there_is_really_no_position(tmp_path, connect, none_when_empty):
    mt5 = FakeMT5("US100")
    mt5.none_when_empty = none_when_empty
    engine = make_engine(tmp_path, connect(mt5), FakeStrategy(entry=1), CFD)
    assert cycle(engine)
    assert mt5.entries() == [("US100", 0)]


SCENARIOS = ["flat", "holding", "exit_pending", "roll", "roll_pending", "limit"]


def prepare(scenario, tmp_path, connect):
    """시나리오별로 실패를 넣기 직전 상태를 만든다. 다음 사이클은 진입 신호가 있는 새 봉."""
    futures = scenario.startswith("roll")
    mt5 = FakeMT5("US100", OLD, contracts=(NEW,))
    strat = FakeStrategy()
    engine = make_engine(tmp_path, connect(mt5), strat, FUTURES if futures else CFD,
                         close_all_on_daily_limit=True)
    if scenario != "flat":
        mt5.hold(1, OLD if futures else "US100")
    if scenario in ("exit_pending", "roll_pending", "limit"):
        mt5.reject_close = True
    if scenario == "exit_pending":
        strat.exit_long = True
    if scenario == "limit":
        mt5.held[0].profit = -400.0
    if scenario != "roll":
        assert cycle(engine)
    strat.exit_long = False
    strat.entry = -1 if scenario == "exit_pending" else 1
    mt5.bars += 1
    mt5.requests.clear()
    return mt5, engine


@pytest.mark.parametrize("closes_ok", [True, False])
@pytest.mark.parametrize("from_here_on", [False, True])
@pytest.mark.parametrize("nth", [1, 2, 3, 4, 5])
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_query_failure_at_any_point_never_doubles_positions(tmp_path, connect, scenario, nth, from_here_on, closes_ok):
    mt5, engine = prepare(scenario, tmp_path, connect)
    mt5.reject_close = not closes_ok
    start = mt5.calls
    mt5.fail_positions = lambda call: call - start == nth or (from_here_on and call - start > nth)
    cycle(engine)
    if mt5.calls - start >= nth and nth < 5:  # 5번째는 롤오버 재진입이 끝난 뒤의 조회
        assert mt5.entries() == []
    assert len(mt5.held) <= 1
    mt5.fail_positions = lambda call: False
    mt5.reject_close = False
    for _ in range(3):  # 회복
        assert cycle(engine)
        assert len(mt5.held) <= 1
    assert "closed_by_server" not in actions(tmp_path)
    if scenario != "flat" and scenario != "holding":
        assert mt5.exits().count(1) >= 1 and all(p.ticket != 1 for p in mt5.held)  # 청산이 이어짐
    if scenario == "limit":
        assert mt5.entries() == []


def test_new_bar_is_judged_after_recovery_within_the_same_bar(tmp_path, connect):
    mt5, engine = prepare("flat", tmp_path, connect)
    start = mt5.calls
    mt5.fail_positions = lambda call: call - start == 3  # 진입 판단용 조회
    cycle(engine)
    assert mt5.entries() == [] and any("포지션 조회 실패" in m for m in engine.notifier.messages)
    cycle(engine)
    cycle(engine)
    assert mt5.entries() == [("US100", 0)]


def test_unknown_positions_after_roll_close_skip_reopen(tmp_path, connect):
    mt5, engine = prepare("roll", tmp_path, connect)
    mt5.fail_positions = lambda call: call == 4  # 이전 월물 청산 직후의 확인 조회
    cycle(engine)
    assert mt5.exits() == [1] and mt5.entries() == []
    assert any("재진입을 하지 않습니다" in m for m in engine.notifier.messages)


# -- H. 일일 손익 조회 실패 ------------------------------------------------------------
def test_daily_pnl_raises_on_failed_queries(connect):
    mt5 = FakeMT5("US100")
    broker = connect(mt5)
    mt5.deals = [NS(profit=-50.0, commission=-1.0, swap=0.0, type=0)]
    mt5.hold(1, "US100", profit=-9.0)
    assert broker.daily_pnl("US100")[1:] == (-60.0, 10051.0)
    mt5.fail_deals = True
    with pytest.raises(BrokerError, match="거래 내역 조회 실패"):
        broker.daily_pnl("US100")
    mt5.fail_deals = False
    mt5.fail_positions = lambda call: True
    with pytest.raises(BrokerError, match="포지션 조회 실패"):
        broker.daily_pnl("US100")


@pytest.mark.parametrize("none_when_empty", [False, True])
def test_daily_pnl_is_zero_without_deals(connect, none_when_empty):
    mt5 = FakeMT5("US100")
    mt5.none_when_empty = none_when_empty
    assert connect(mt5).daily_pnl("US100")[1:] == (0, 10000.0)


def test_no_entry_while_daily_loss_is_unknown(tmp_path, connect):
    mt5 = FakeMT5("US100")
    mt5.deals = [NS(profit=-400.0, commission=0.0, swap=0.0, type=0)]
    mt5.fail_deals = True
    engine = make_engine(tmp_path, connect(mt5), FakeStrategy(entry=1), CFD)
    assert not cycle(engine)
    mt5.fail_deals = False
    assert cycle(engine)
    assert mt5.requests == [] and engine.risk.halted_day is not None


# -- J. 반올림된 손절가 ------------------------------------------------------------------
@pytest.mark.parametrize("direction, price", [(1, 100.2), (-1, 100.0)])
def test_stop_equal_to_entry_after_rounding_is_refused(connect, direction, price):
    mt5 = FakeMT5("US100")
    broker = connect(mt5)
    res = broker.open_position("US100", direction, 1, price - direction * 0.003, MAGIC, "trend")
    assert not res.ok and "손절가" in res.message and mt5.requests == []
    res = broker.open_position("US100", direction, 1, price - direction * 0.01, MAGIC, "trend")
    assert res.ok and mt5.requests[0]["sl"] == pytest.approx(price - direction * 0.01)


def test_stop_rounded_to_zero_is_refused(connect):
    mt5 = FakeMT5("US100")  # MT5 는 손절가 0 을 '손절 없음'으로 본다
    assert not connect(mt5).open_position("US100", 1, 1, 0.003, MAGIC, "trend").ok
    assert mt5.requests == []


def test_tiny_atr_entry_is_notified_not_sent(tmp_path, connect):
    mt5 = FakeMT5("US100")
    engine = make_engine(tmp_path, connect(mt5), FakeStrategy(entry=1, atr=0.001), CFD)
    cycle(engine)
    cycle(engine)
    assert mt5.requests == [] and sum("진입 실패" in m for m in engine.notifier.messages) == 1
