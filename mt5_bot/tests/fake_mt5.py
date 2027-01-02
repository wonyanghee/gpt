"""가짜 MetaTrader5 모듈 (헤징 계좌). 실제 MT5Broker 를 터미널 없이 시험한다."""
from __future__ import annotations

from types import SimpleNamespace as NS

import numpy as np

T0 = 1767571200  # 2026-01-05 00:00 (서버 시각)
FAR = 4102444800  # 먼 만기


class FakeMT5:
    POSITION_TYPE_BUY, POSITION_TYPE_SELL = 0, 1
    ORDER_TYPE_BUY, ORDER_TYPE_SELL = 0, 1
    DEAL_TYPE_BUY, DEAL_TYPE_SELL = 0, 1
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    TRADE_ACTION_DEAL, ORDER_TIME_GTC = 1, 0
    TRADE_RETCODE_PLACED, TRADE_RETCODE_DONE, TRADE_RETCODE_DONE_PARTIAL = 10008, 10009, 10010
    SYMBOL_TRADE_MODE_DISABLED = 0
    TIMEFRAME_M15 = 15

    def __init__(self, *symbols, contracts=()):
        self.symbols = {*symbols, *contracts}
        self.contracts = contracts  # 거래 가능한 월물 (만기가 가까운 순서)
        self.bars = 100
        self.day = 0  # 호가 시각을 며칠 뒤로
        self.bid, self.ask, self.digits = 100.0, 100.2, 2
        self.held: list = []
        self.deals: list = []
        self.requests: list[dict] = []
        self.reject_close = False
        self.next_ticket = 100
        self.error = (1, "Success")
        self.calls = 0  # positions_get 호출 횟수
        self.fail_positions = lambda call: False
        self.fail_deals = False
        self.no_tick: set[str] = set()  # 호가 조회가 실패하는 종목
        self.none_when_empty = False

    def hold(self, ticket, symbol, direction=1, volume=1.0, profit=0.0, magic=240001):
        self.held.append(NS(ticket=ticket, symbol=symbol, type=0 if direction > 0 else 1, volume=volume,
                            price_open=100.0, sl=100.0 - 10 * direction, profit=profit, comment="trend", magic=magic))

    def _result(self, rows, failed):
        self.error = (-10004, "No IPC connection") if failed else (1, "Success")
        if failed or (self.none_when_empty and not rows):
            return None
        return tuple(rows)

    def last_error(self):
        return self.error

    def positions_get(self):
        self.calls += 1
        return self._result(self.held, self.fail_positions(self.calls))

    def history_deals_get(self, start, end):
        return self._result(self.deals, self.fail_deals)

    def account_info(self):
        return NS(login=0, server="fake", balance=10000.0, equity=10000.0, currency="USD",
                  trade_mode=0, margin_mode=2)

    def symbol_select(self, symbol, enable):
        return symbol in self.symbols

    def symbol_info(self, symbol):
        return NS(point=10.0 ** -self.digits, digits=self.digits, trade_stops_level=0, filling_mode=1,
                  volume_min=0.01, volume_step=0.01, volume_max=100.0)

    def symbols_get(self, group):
        return tuple(NS(name=s, trade_mode=4, expiration_time=FAR + i) for i, s in enumerate(self.contracts))

    def symbol_info_tick(self, symbol):
        if symbol in self.no_tick:
            return None
        return NS(bid=self.bid, ask=self.ask, time=T0 + 43200 + 86400 * self.day)

    def copy_rates_from_pos(self, symbol, timeframe, start, count):
        rows = [(T0 + 900 * i, 100.0, 100.5, 99.5, 100.0, 100) for i in range(self.bars)]
        names = ["time", "open", "high", "low", "close", "tick_volume"]
        return np.array(rows, dtype=[(n, "i8" if n in ("time", "tick_volume") else "f8") for n in names])[-count:]

    def order_send(self, req):
        self.requests.append(req)
        price = req["price"]
        if "position" in req:
            if self.reject_close or all(p.ticket != req["position"] for p in self.held):
                return NS(retcode=10006, comment="rejected", order=0, price=0.0, volume=0.0)
            self.held = [p for p in self.held if p.ticket != req["position"]]
            return NS(retcode=10009, comment="done", order=1, price=price, volume=req["volume"])
        self.next_ticket += 1
        self.held.append(NS(ticket=self.next_ticket, symbol=req["symbol"], type=req["type"], volume=req["volume"],
                            price_open=price, sl=req["sl"], profit=0.0, comment=req["comment"], magic=req["magic"]))
        return NS(retcode=10009, comment="done", order=self.next_ticket, price=price, volume=req["volume"])

    # -- 확인용 ---------------------------------------------------------------
    def entries(self):
        return [(r["symbol"], r["type"]) for r in self.requests if "position" not in r]

    def exits(self):
        return [r["position"] for r in self.requests if "position" in r]
