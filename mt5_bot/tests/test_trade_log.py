"""거래 기록 CSV: server_time 열, key 채우기, 옛 형식 파일 보존, 기록 실패 시 매매 계속."""
import csv
from datetime import datetime

import pytest

from bot.broker import BrokerError, DryRunBroker, Position, StopEvent, Tick
from bot.config import config_from_dict
from bot.engine import Engine
from bot.notify import TradeLog
from bot.sim import SimBroker, SimSymbol, make_synthetic_bars
from fakes import FakeBroker, FakeStrategy, RecordingNotifier, make_bars

SERVER_TIME = "2026-01-05T12:00:00"  # FakeBroker.server_now
OLD_FIELDS = [f for f in TradeLog.FIELDS if f != "server_time"]


def read(path):
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def make_engine(tmp_path, broker, strat=None, symbols=None, **risk):
    symbols = symbols or [{"key": "NASDAQ", "symbol": "US100"}]
    cfg = config_from_dict({
        "symbols": [{"strategies": ["trend"], "htf_timeframe": None, "lot": 1, **s} for s in symbols],
        "risk": risk,
    })
    strat = strat or FakeStrategy()
    return Engine(cfg, broker, RecordingNotifier(), TradeLog(tmp_path / "trades.csv", "TEST"),
                  strategies={s.key: {"trend": strat} for s in cfg.symbols})


def cfd_broker():
    broker = FakeBroker()
    broker.set_symbol("US100")
    return broker


def open_then_exit(engine, broker, strat):
    """진입 → 반대 신호 청산."""
    engine.run_once()
    strat.entry, strat.exit_long = 0, True
    broker.rates["US100"] = make_bars(len(broker.rates["US100"]) + 1)
    engine.run_once()


# -- 열과 값 -----------------------------------------------------------------
def test_open_and_close_rows_have_key_and_server_time(tmp_path):
    strat, broker = FakeStrategy(entry=1), cfd_broker()
    engine = make_engine(tmp_path, broker, strat)
    before = datetime.now().replace(microsecond=0)
    open_then_exit(engine, broker, strat)
    after = datetime.now()
    rows = read(tmp_path / "trades.csv")
    assert [r["action"] for r in rows] == ["open", "close"]
    assert {r["key"] for r in rows} == {"NASDAQ"}
    assert {r["server_time"] for r in rows} == {SERVER_TIME}
    # time 은 그대로 기록한 PC 의 시각
    assert all(before <= datetime.fromisoformat(r["time"]) <= after for r in rows)


def test_server_time_is_last_column_and_others_unchanged():
    assert TradeLog.FIELDS == [
        "time", "mode", "key", "symbol", "action", "direction", "volume",
        "price", "sl", "strategy", "reason", "ticket", "profit", "server_time",
    ]


def test_server_time_is_asked_for_the_traded_symbol(tmp_path):
    broker = cfd_broker()
    broker.set_symbol("XAUUSD")
    times = {"US100": datetime(2026, 1, 5, 12), "XAUUSD": datetime(2026, 1, 5, 11, 59, 30)}
    broker.server_now = times.__getitem__
    engine = make_engine(tmp_path, broker, FakeStrategy(entry=1),
                         [{"key": "NASDAQ", "symbol": "US100"}, {"key": "GOLD", "symbol": "XAUUSD"}])
    engine.run_once()
    assert {r["key"]: r["server_time"] for r in read(tmp_path / "trades.csv")} == {
        "NASDAQ": "2026-01-05T12:00:00", "GOLD": "2026-01-05T11:59:30"}


def test_demo_rows_use_simulated_time(tmp_path):
    bars = make_synthetic_bars(2400 + 960, 2650, 1.6, seed=3)
    broker = SimBroker({"XAUUSD": SimSymbol(bars, "M15", 100, 0.3)}, balance=10000, start_index=2399)
    cfg = config_from_dict({"risk": {"sizing": "risk_pct"}, "symbols": [
        {"key": "GOLD", "symbol": "XAUUSD", "strategies": ["breakout", "trend"]}]})
    engine = Engine(cfg, broker, RecordingNotifier(), TradeLog(tmp_path / "t.csv", "SIM"))
    while True:
        engine.run_once()
        if not broker.advance():
            break
    rows = read(tmp_path / "t.csv")
    assert {r["action"] for r in rows} == {"open", "close", "stop"}
    assert {r["key"] for r in rows} == {"GOLD"}
    exits = {r["ticket"]: r["server_time"] for r in rows if r["action"] != "open"}
    assert exits == {str(t.ticket): t.exit_time.isoformat() for t in broker.closed}


# -- key ---------------------------------------------------------------------
def test_stop_row_key_on_first_cycle_after_restart(tmp_path):
    """재시작 직후 첫 사이클에서 활성 종목을 정하기 전에 손절돼도 key 가 찍힌다 (드라이런)."""
    market = cfd_broker()
    dry = DryRunBroker(market, tmp_path / "state.json", initial_balance=5000)
    dry._load()
    engine = make_engine(tmp_path, dry)
    dry.open_position("US100", 1, 1, 99.0, engine.cfg.magic, "trend")
    market.ticks["US100"] = Tick(98.0, 98.2, datetime(2026, 1, 5, 12))
    engine.run_once()
    (row,) = read(tmp_path / "trades.csv")
    assert (row["action"], row["key"], row["server_time"]) == ("stop", "NASDAQ", SERVER_TIME)


def test_closed_by_server_row_has_key(tmp_path):
    broker = cfd_broker()
    engine = make_engine(tmp_path, broker, FakeStrategy(entry=1))
    engine.run_once()
    engine.run_once()  # 새 포지션이 목록에 보인 것을 확인
    broker.open_positions.clear()
    engine.run_once()
    row = read(tmp_path / "trades.csv")[-1]
    assert (row["action"], row["key"], row["server_time"]) == ("closed_by_server", "NASDAQ", SERVER_TIME)


def test_daily_limit_close_row_has_key(tmp_path):
    broker = cfd_broker()
    engine = make_engine(tmp_path, broker, close_all_on_daily_limit=True, daily_max_loss_pct=3.0)
    broker.open_positions.append(Position(1, "US100", 1, 1, 100.0, 90.0, 0.0, "trend"))
    broker.pnl = -350.0
    engine.run_once()
    (row,) = read(tmp_path / "trades.csv")
    assert (row["action"], row["key"]) == ("close", "NASDAQ")


def futures_broker():
    broker = FakeBroker()
    broker.set_symbol("MNQH27")
    broker.set_symbol("MNQZ26")
    broker.active["NASDAQ"] = "MNQH27"
    return broker


FUTURES = [{"key": "NASDAQ", "type": "futures", "root": "MNQ"}]


def test_rollover_rows_have_key(tmp_path):
    broker = futures_broker()
    broker.open_positions.append(Position(1, "MNQZ26", 1, 1, 150.0, 90.0, 0.0, "trend"))
    make_engine(tmp_path, broker, symbols=FUTURES).run_once()
    rows = read(tmp_path / "trades.csv")
    assert [(r["action"], r["symbol"], r["key"]) for r in rows] == [
        ("close", "MNQZ26", "NASDAQ"), ("open", "MNQH27", "NASDAQ")]


def test_old_contract_stop_and_server_close_have_key(tmp_path):
    broker = futures_broker()
    engine = make_engine(tmp_path, broker, symbols=FUTURES)
    old = Position(1, "MNQZ26", 1, 1, 150.0, 90.0, 0.0, "trend")
    engine.known_positions[2] = Position(2, "MNQZ26", -1, 1, 150.0, 160.0, 0.0, "trend")
    broker.check_stops = lambda: [StopEvent(old, 90.0, -60.0)]
    engine.run_once()
    rows = read(tmp_path / "trades.csv")
    assert [(r["action"], r["key"]) for r in rows] == [("stop", "NASDAQ"), ("closed_by_server", "NASDAQ")]


def test_key_lookup_prefers_exact_then_longest_root(tmp_path):
    engine = make_engine(tmp_path, FakeBroker(), symbols=[
        {"key": "A", "type": "futures", "root": "GC"},
        {"key": "B", "type": "futures", "root": "GCX"},
        {"key": "C", "symbol": "GCSPOT"},
    ])
    assert engine._key_for("GCZ26") == "A"
    assert engine._key_for("GCXZ26") == "B"
    assert engine._key_for("GCSPOT") == "C"
    assert engine._key_for("US100") == ""  # 설정에 없는 종목


# -- 서버 시각 조회 실패 ---------------------------------------------------------
def _raise(_symbol):
    raise BrokerError("호가 조회 실패")


@pytest.mark.parametrize("server_now", [_raise, lambda s: None, lambda s: datetime(1970, 1, 1)])
def test_server_time_failure_leaves_blank_and_trading_continues(tmp_path, server_now):
    strat, broker = FakeStrategy(entry=1), cfd_broker()
    broker.server_now = server_now
    engine = make_engine(tmp_path, broker, strat)
    open_then_exit(engine, broker, strat)
    broker.check_stops = lambda: [
        StopEvent(Position(t, "US100", 1, 1, 100.0, 99.0, 0.0, "trend"), 99.0, -1.0) for t in (8, 9)]
    engine.run_once()
    assert [o[0] for o in broker.orders] == ["open", "close"]
    rows = read(tmp_path / "trades.csv")
    assert [r["action"] for r in rows] == ["open", "close", "stop", "stop"]
    assert all(r["server_time"] == "" and r["key"] == "NASDAQ" for r in rows)
    assert not any("오류" in m or "실패" in m for m in engine.notifier.messages)


# -- 기록 파일 문제 --------------------------------------------------------------
def test_log_write_failure_does_not_stop_trading(tmp_path):
    strat, broker = FakeStrategy(entry=1), cfd_broker()
    engine = make_engine(tmp_path, broker, strat)

    def locked(**row):
        raise PermissionError("파일이 열려 있음")

    engine.trade_log.write = locked
    engine.run_once()
    # 손절 2건을 처리한 뒤 같은 사이클에서 청산과 반대 진입까지 이어진다
    broker.check_stops = lambda: [
        StopEvent(Position(t, "US100", 1, 1, 100.0, 99.0, 0.0, "trend"), 99.0, -1.0) for t in (8, 9)]
    strat.entry, strat.exit_long = -1, True
    broker.rates["US100"] = make_bars(101)
    engine.run_once()
    assert [o[0] for o in broker.orders] == ["open", "close", "open"]
    messages = engine.notifier.messages
    assert sum(m.startswith("손절") for m in messages) == 2
    assert any("거래 기록 실패" in m for m in messages)


def write_old(path):
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(OLD_FIELDS)
        w.writerow(["2026-01-01T00:00:00", "LIVE", "", "US100", "close"] + [""] * 8)
    return path.read_bytes()


def test_old_format_file_is_preserved_and_new_file_started(tmp_path):
    path = tmp_path / "trades.csv"
    old = write_old(path)
    tl = TradeLog(path, "TEST")
    tl.write(symbol="US100", action="open", server_time=SERVER_TIME)
    tl.write(symbol="US100", action="close", server_time=SERVER_TIME)
    backups = list(tmp_path.glob("trades.old-*.csv"))
    assert len(backups) == 1 and backups[0].read_bytes() == old
    rows = read(path)
    assert [r["action"] for r in rows] == ["open", "close"]
    assert all(list(r) == TradeLog.FIELDS and r["server_time"] == SERVER_TIME for r in rows)


def test_existing_backups_are_not_overwritten(tmp_path):
    path = tmp_path / "trades.csv"
    for _ in range(3):  # 같은 초에 여러 번 바뀌어도 모두 남는다
        write_old(path)
        TradeLog(path, "TEST").write(action="open")
    assert len(list(tmp_path.glob("trades.old-*.csv"))) == 3


def test_current_format_file_is_appended(tmp_path):
    path = tmp_path / "trades.csv"
    TradeLog(path, "TEST").write(action="open", reason="한글, 쉼표")
    TradeLog(path, "TEST").write(action="close")  # 재시작
    assert [r["action"] for r in read(path)] == ["open", "close"]
    assert list(tmp_path.iterdir()) == [path]


def test_empty_file_gets_header(tmp_path):
    path = tmp_path / "trades.csv"
    path.touch()
    TradeLog(path, "TEST").write(action="open")
    assert [r["action"] for r in read(path)] == ["open"]
    assert list(tmp_path.iterdir()) == [path]


def test_old_file_untouched_when_it_cannot_be_renamed(tmp_path, monkeypatch):
    path = tmp_path / "trades.csv"
    old = write_old(path)

    def locked(self, target):
        raise PermissionError("다른 프로그램이 사용 중")

    monkeypatch.setattr(type(path), "rename", locked)
    with pytest.raises(PermissionError):
        TradeLog(path, "TEST").write(action="open")
    assert path.read_bytes() == old
