"""
한텍 선물 자동매매 (G1) — Hantec Markets MT5 전용 주문 실행기
- US100 / XAUUSD 심볼 규격(filling_mode, trade_stops_level, volume_step) 자동 감지
- 연결 끊김 시 자동 재접속(ensure_connected)
- 짝수 2분할 주문(Leg A / Leg B) + 본절(BE) 스탑 자동 이동
"""
import os
import pandas as pd

try:
    import MetaTrader5 as mt5
    MT5_OK = True
except ImportError:
    mt5 = None
    MT5_OK = False


class HantecMT5Broker:
    def __init__(self, scfg: dict):
        self.scfg = scfg
        self.mode = os.getenv("EXECUTION_MODE", "DRY_RUN").upper()
        self.connected = False

    def connect(self) -> bool:
        if not MT5_OK:
            return False
        kwargs = {}
        if os.getenv("MT5_PATH"):
            kwargs["path"] = os.getenv("MT5_PATH")
        if os.getenv("MT5_LOGIN") and os.getenv("MT5_PASSWORD") and os.getenv("MT5_SERVER"):
            kwargs.update({"login": int(os.getenv("MT5_LOGIN")), "password": os.getenv("MT5_PASSWORD"), "server": os.getenv("MT5_SERVER")})
        if not mt5.initialize(**kwargs):
            raise RuntimeError(f"한텍 MT5 초기화 실패: {mt5.last_error()}")
        acc = mt5.account_info()
        if self.mode == "DEMO" and acc and acc.trade_mode == mt5.ACCOUNT_TRADE_MODE_REAL:
            raise RuntimeError("안전 차단: EXECUTION_MODE=DEMO인데 한텍 실계좌가 연결되어 있습니다.")
        self.connected = True
        return True

    def ensure_connected(self) -> bool:
        if not MT5_OK:
            return False
        if not self.connected or mt5.terminal_info() is None:
            try:
                return self.connect()
            except Exception:
                return False
        return True

    def disconnect(self):
        if MT5_OK and self.connected:
            mt5.shutdown()
            self.connected = False

    def get_balance(self) -> float:
        if not self.ensure_connected():
            return 10000.0
        acc = mt5.account_info()
        return float(acc.balance) if acc else 10000.0

    @staticmethod
    def _detect_filling_mode(info) -> int:
        # 한텍 심볼의 filling_mode 비트마스크 자동 감지 (FOK=1, IOC=2)
        fm = getattr(info, "filling_mode", 0)
        if fm & 2:
            return mt5.ORDER_FILLING_IOC
        if fm & 1:
            return mt5.ORDER_FILLING_FOK
        return mt5.ORDER_FILLING_RETURN

    def fetch_mtf_rates(self, symbol: str) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
        if not self.ensure_connected():
            return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
        fb = self.scfg["windowControls"]["fetchBars"]
        fl = self.scfg["windowControls"]["hardMinimumFloors"]
        c_m5 = max(int(fb.get("M5", 500)), int(fl["minFetchM5"]))
        c_h1 = max(int(fb.get("H1", 240)), int(fl["minFetchH1"]))
        c_d1 = max(int(fb.get("D1", 90)), int(fl["minFetchD1"]))
        mt5.symbol_select(symbol, True)
        dfs = []
        for tf, cnt in [(mt5.TIMEFRAME_M5, c_m5), (mt5.TIMEFRAME_H1, c_h1), (mt5.TIMEFRAME_D1, c_d1)]:
            rates = mt5.copy_rates_from_pos(symbol, tf, 0, cnt)
            if rates is None or len(rates) == 0:
                dfs.append(pd.DataFrame())
                continue
            df = pd.DataFrame(rates)
            df["Datetime"] = pd.to_datetime(df["time"], unit="s", utc=True)
            df = df.rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close", "tick_volume": "Volume"})
            dfs.append(df.set_index("Datetime")[["Open", "High", "Low", "Close", "Volume"]])
        return dfs[0], dfs[1], dfs[2]

    def open_split_order(self, symbol: str, side: str, sl: float, tp1: float, tp2: float, magic: int, risk_pct: float) -> list[dict]:
        if self.mode == "DRY_RUN" or not self.ensure_connected():
            return [
                {"dry_run": True, "version": "G1", "leg": "A", "symbol": symbol, "side": side, "lot": 0.05, "sl": round(sl, 2), "tp": round(tp1, 2)},
                {"dry_run": True, "version": "G1", "leg": "B", "symbol": symbol, "side": side, "lot": 0.05, "sl": round(sl, 2), "tp": round(tp2, 2)},
            ]
        info = mt5.symbol_info(symbol)
        max_sp = self.scfg["globalGuards"]["symbolSpecs"].get(symbol, {}).get("maxSpreadPoints", 120)
        if not info or info.spread > max_sp:
            return [{"skipped": True, "reason": f"한텍 스프레드 상한 초과 ({info.spread if info else -1} > {max_sp})"}]

        tick = mt5.symbol_info_tick(symbol)
        otype = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL
        price = tick.ask if side == "BUY" else tick.bid
        min_stop_dist = max(getattr(info, "trade_stops_level", 0) * info.point, info.point * 10)
        if abs(price - sl) < min_stop_dist:
            sl = (price - min_stop_dist) if side == "BUY" else (price + min_stop_dist)

        sl_dist = abs(price - sl)
        risk_money = self.get_balance() * (risk_pct / 100.0)
        tick_size = info.trade_tick_size or info.point
        tick_val = info.trade_tick_value or 1.0
        raw_lots = risk_money / max((sl_dist / tick_size) * tick_val, 1e-6)
        step = info.volume_step or 0.01
        leg_lot = max(info.volume_min or 0.01, min(info.volume_max or 100.0, round((raw_lots / 2.0) / step) * step))
        filling = self._detect_filling_mode(info)

        out = []
        for leg, tp in [("A", tp1), ("B", tp2)]:
            res = mt5.order_send({
                "action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": round(leg_lot, 4),
                "type": otype, "price": round(price, info.digits), "sl": round(sl, info.digits),
                "tp": round(tp, info.digits), "deviation": 25, "magic": magic, "comment": f"HANTEC_G1_{leg}",
                "type_time": mt5.ORDER_TIME_GTC, "type_filling": filling,
            })
            out.append({"leg": leg, "retcode": res.retcode if res else -1, "order": res.order if res else 0, "lot": leg_lot})
        return out

    def check_and_move_breakeven(self, symbol: str, buffer_points: int = 5) -> list[str]:
        moved = []
        if self.mode == "DRY_RUN" or not self.ensure_connected():
            return moved
        positions = mt5.positions_get(symbol=symbol) or []
        magics_with_a = {p.magic for p in positions if "HANTEC_G1_A" in (p.comment or "")}
        info = mt5.symbol_info(symbol)
        if not info:
            return moved
        for p in positions:
            if "HANTEC_G1_B" in (p.comment or "") and p.magic not in magics_with_a:
                buf = max(buffer_points, getattr(info, "trade_stops_level", 0)) * info.point
                new_sl = round((p.price_open + buf) if p.type == mt5.POSITION_TYPE_BUY else (p.price_open - buf), info.digits)
                if (p.type == mt5.POSITION_TYPE_BUY and p.sl >= new_sl) or (p.type == mt5.POSITION_TYPE_SELL and 0 < p.sl <= new_sl):
                    continue
                res = mt5.order_send({"action": mt5.TRADE_ACTION_SLTP, "position": p.ticket, "symbol": symbol, "sl": new_sl, "tp": p.tp})
                if res and res.retcode == mt5.TRADE_RETCODE_DONE:
                    moved.append(f"{symbol} Leg B 본절 이동 완료 (SL={new_sl})")
        return moved
