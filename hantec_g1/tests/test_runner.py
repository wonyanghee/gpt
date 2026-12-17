"""
G1Runner 운영 안정화 검증 (가짜 브로커, MT5 불필요)
실행: python tests/test_runner.py
"""
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import live_ai_trader as lat  # noqa: E402
import mt5_broker  # noqa: E402

CFG = json.loads((ROOT / "strategies_config.json").read_text(encoding="utf-8"))
CFG["globalGuards"]["rolloverBlackoutKST"]["enabled"] = False


class FakeBroker:
    def __init__(self, equity=10000.0, open_=True, fail=()):
        self.equity, self.open_, self.fail = equity, open_, set(fail)
        self.fetched, self.be_checked = [], []

    def get_equity(self): return self.equity
    def market_state(self, s, age): return (self.open_, "" if self.open_ else "시세 정지")
    def check_and_move_breakeven(self, s, buf): self.be_checked.append(s); return []
    def position_summary(self, s): return {"sets": {}, "others": 0}

    def fetch_mtf_rates(self, s):
        if s in self.fail:
            raise RuntimeError(f"{s} 시세 오류")
        self.fetched.append(s)
        idx = pd.date_range("2026-12-15 15:00", periods=3, freq="5min", tz="UTC")
        df = pd.DataFrame({"Open": 1.0, "High": 1.0, "Low": 1.0, "Close": 1.0, "Volume": 1}, index=idx)
        return df, df, df


def make_runner(broker, db, symbols=("US100", "XAUUSD")):
    calls = []
    lat.run_cycle = lambda sym, *a, **k: calls.append(sym) or False  # 분석·주문은 다른 테스트에서 검증
    r = lat.G1Runner(CFG, None, broker, db, list(symbols), notify=lambda m: None)
    return r, calls


def tmpdb():
    d = tempfile.mkdtemp()
    return lat.init_db(os.path.join(d, "t.db"))


def test_state_persists_across_restart():
    db = tmpdb()
    b = FakeBroker(equity=10000.0)
    r, calls = make_runner(b, db)
    r.step()
    assert calls == ["US100", "XAUUSD"]
    b.equity = 9600.0  # -4% → 잠금
    r.step()
    assert r.locked
    # 재시작: 잠금·일 시작 평가금액·처리한 봉 유지
    r2, calls2 = make_runner(b, db)
    assert r2.locked and r2.day_eq == 10000.0
    r2.step()
    assert calls2 == []  # 잠금 → 신규 분석 없음
    assert not r2_warned(r2, b)  # 재시작 후 잠금 경고를 다시 보내지 않음
    # 잠금 해제 + 손실 회복 상태에서 재시작: 같은 봉은 다시 처리하지 않음
    db.execute("UPDATE g1_state SET value='false' WHERE key='locked'"); db.commit()
    b.equity = 10000.0
    r3, calls3 = make_runner(b, db)
    r3.step()
    assert not r3.locked and calls3 == []


def r2_warned(r, b):
    msgs = []
    r.notify = msgs.append
    r.step()
    return any("일일 최대 손실" in m for m in msgs)


def test_market_closed_skips_everything():
    b = FakeBroker(open_=False)
    r, calls = make_runner(b, tmpdb())
    r.step()
    assert calls == [] and b.fetched == [] and b.be_checked == []


def test_error_isolation_and_restart_exit():
    b = FakeBroker(fail={"US100"})
    r, calls = make_runner(b, tmpdb())
    r.step()
    assert calls == ["XAUUSD"] and r.consec_err == 1  # 한 종목 오류가 다른 종목을 막지 않음
    r.max_consec_err = 3
    try:
        for _ in range(5):
            r.step()
        raise AssertionError("연속 오류 재시작 미발생")
    except SystemExit as e:
        assert e.code == lat.EXIT_RESTART


def test_instance_lock():
    d = tempfile.mkdtemp()
    p = os.path.join(d, "g1.lock")
    a, b = lat.InstanceLock(p), lat.InstanceLock(p)
    assert a.acquire()
    assert not b.acquire()  # 중복 실행 차단
    a.release()
    assert b.acquire(); b.release()


def test_market_state_tick_idle():
    t = {"now": 1000.0}

    class F:
        SYMBOL_TRADE_MODE_FULL = 4
        def __init__(self): self.tick = 500
        def terminal_info(self): return NS()
        def symbol_info(self, s): return NS(trade_mode=4)
        def symbol_info_tick(self, s): return NS(time=self.tick)

    f = F()
    mt5_broker.mt5, mt5_broker.MT5_OK = f, True
    orig = mt5_broker.time.time
    mt5_broker.time.time = lambda: t["now"]
    try:
        br = mt5_broker.HantecMT5Broker(CFG); br.connected = True
        assert br.market_state("US100", 600)[0] is False        # 첫 관측: 확인 중
        f.tick = 501; t["now"] += 5
        assert br.market_state("US100", 600)[0] is True         # 틱 움직임 → 열림
        t["now"] += 700
        ok, why = br.market_state("US100", 600)
        assert ok is False and "시세 정지" in why                # 10분 넘게 정지 → 대기
        f.tick = 900; t["now"] += 1
        assert br.market_state("US100", 600)[0] is True         # 재개
    finally:
        mt5_broker.time.time = orig


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); print("PASS", name)
