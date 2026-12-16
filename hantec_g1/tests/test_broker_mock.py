"""
MT5 없이 mt5_broker 주문·본절 로직을 가짜 MT5 객체로 검증
실행: python -m pytest tests -q   (또는 python tests/test_broker_mock.py)
"""
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import mt5_broker  # noqa: E402

CFG = json.loads((ROOT / "strategies_config.json").read_text(encoding="utf-8"))


class FakeMT5:
    TRADE_ACTION_DEAL, TRADE_ACTION_SLTP = 1, 6
    ORDER_TYPE_BUY, ORDER_TYPE_SELL = 0, 1
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    ORDER_TIME_GTC = 0
    TRADE_RETCODE_DONE = 10009
    POSITION_TYPE_BUY, POSITION_TYPE_SELL = 0, 1
    DEAL_ENTRY_IN, DEAL_ENTRY_OUT = 0, 1
    DEAL_REASON_SL, DEAL_REASON_TP, DEAL_REASON_CLIENT = 4, 5, 0

    def __init__(self, fail_legs=(), balance=10000.0, vmin=0.01):
        self.sent, self.fail_legs = [], list(fail_legs)
        self.balance, self.positions, self.deals = balance, [], []
        self.info = NS(spread=30, point=0.01, digits=2, trade_tick_size=0.01, trade_tick_value=0.01,
                       trade_stops_level=0, volume_step=0.01, volume_min=vmin, volume_max=100.0, filling_mode=2)
        self.tick = NS(ask=20000.0, bid=19999.6, time=int(time.time()))

    def terminal_info(self): return NS()
    margin_per_lot = 100.0
    margin_free = None

    def account_info(self):
        mf = self.balance if self.margin_free is None else self.margin_free
        return NS(balance=self.balance, equity=self.balance, margin_free=mf, trade_mode=0)

    def order_calc_margin(self, otype, symbol, volume, price): return volume * self.margin_per_lot
    def symbol_info(self, s): return self.info
    def symbol_info_tick(self, s): return self.tick
    def positions_get(self, symbol=None): return self.positions
    def history_deals_get(self, a, b): return self.deals
    def last_error(self): return (0, "")

    def order_send(self, req):
        self.sent.append(req)
        leg = req.get("comment", "")[-1:]
        if leg in self.fail_legs:
            self.fail_legs.remove(leg)
            return NS(retcode=10006, comment="rejected", order=0, price=0)
        return NS(retcode=self.TRADE_RETCODE_DONE, comment="done", order=len(self.sent), price=req.get("price"))


def make(fake, mode="DEMO"):
    mt5_broker.mt5, mt5_broker.MT5_OK = fake, True
    b = mt5_broker.HantecMT5Broker(CFG)
    b.mode, b.connected = mode, True
    return b


def test_split_order_rr_and_risk():
    f = FakeMT5()
    b = make(f)
    r = b.open_split_order("US100", "BUY", 20000.0, 19980.0, 1.5, 3.5, 1.0)
    assert r["status"] == "ok", r
    sl = 19980.0 - 8 * 0.01  # slBufferTicks=8
    risk = 20000.0 - sl
    assert abs(r["sl"] - round(sl, 2)) < 1e-9
    assert abs(r["tp1"] - round(20000 + risk * 1.5, 2)) < 1e-9
    assert abs(r["tp2"] - round(20000 + risk * 3.5, 2)) < 1e-9
    # 합산 손실 ≤ 1% (100달러)
    loss = 2 * r["lot"] * (risk / 0.01) * 0.01
    assert loss <= 100.0 + 1e-6, loss
    assert len({q["magic"] for q in f.sent}) == 1 and mt5_broker.is_g1_magic(f.sent[0]["magic"])


def test_min_lot_skip():
    f = FakeMT5(balance=100.0, vmin=1.0)
    r = make(f).open_split_order("US100", "BUY", 20000.0, 19900.0, 1.5, 3.5, 1.0)
    assert r["status"] == "skipped" and "최소 랏" in r["reason"] and not f.sent


def test_sl_wrong_side_skip():
    r = make(FakeMT5()).open_split_order("US100", "BUY", 20000.0, 20010.0, 1.5, 3.5, 1.0)
    assert r["status"] == "skipped"


def test_leg_a_fail_no_b():
    f = FakeMT5(fail_legs=["A"])
    r = make(f).open_split_order("US100", "BUY", 20000.0, 19980.0, 1.5, 3.5, 1.0)
    assert r["status"] == "failed" and len(f.sent) == 1


def test_leg_b_retry_then_partial():
    f = FakeMT5(fail_legs=["B", "B"])
    r = make(f).open_split_order("US100", "BUY", 20000.0, 19980.0, 1.5, 3.5, 1.0)
    assert r["status"] == "partial" and len(f.sent) == 3
    f2 = FakeMT5(fail_legs=["B"])
    assert make(f2).open_split_order("US100", "BUY", 20000.0, 19980.0, 1.5, 3.5, 1.0)["status"] == "ok"


def _b_position(magic):
    return NS(ticket=200, magic=magic, comment="HANTEC_G1_B", type=0, price_open=19990.0, sl=19970.0, tp=20060.0, time=int(time.time()))


def test_breakeven_only_after_tp():
    magic = 2001 * 10 ** 6 + 1
    for reason, expect_move in ((FakeMT5.DEAL_REASON_TP, True), (FakeMT5.DEAL_REASON_CLIENT, False)):
        f = FakeMT5()
        f.positions = [_b_position(magic)]
        f.deals = [NS(magic=magic, entry=0, position_id=100, reason=0),
                   NS(magic=magic, entry=0, position_id=200, reason=0),
                   NS(magic=magic, entry=1, position_id=100, reason=reason)]
        msgs = make(f).check_and_move_breakeven("US100", 5)
        moved = any(q.get("action") == FakeMT5.TRADE_ACTION_SLTP for q in f.sent)
        assert moved == expect_move, (reason, msgs)


def test_margin_check():
    f = FakeMT5()
    f.margin_free = 100.0  # 허용 50 (maxMarginUsePct 50%)
    r = make(f).open_split_order("US100", "BUY", 20000.0, 19980.0, 1.5, 3.5, 1.0)
    assert r["status"] == "skipped" and "증거금 부족" in r["reason"] and not f.sent, r
    f2 = FakeMT5(); f2.margin_free = 1e9
    assert make(f2).open_split_order("US100", "BUY", 20000.0, 19980.0, 1.5, 3.5, 1.0)["status"] == "ok"


def test_open_set_count():
    f = FakeMT5()
    f.positions = [NS(magic=2001 * 10 ** 6 + 5), NS(magic=2001 * 10 ** 6 + 5), NS(magic=12345)]
    assert make(f).open_set_count("US100") == 1


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); print("PASS", name)
