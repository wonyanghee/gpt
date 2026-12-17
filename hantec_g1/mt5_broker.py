"""
한텍 선물 자동매매 (G1) — Hantec Markets MT5 전용 주문 실행기
- US100 / XAUUSD 심볼 규격(filling_mode, trade_stops_level, volume_step) 자동 감지
- 연결 끊김 시 자동 재접속(ensure_connected)
- 짝수 2분할 주문(Leg A / Leg B) + 본절(BE) 스탑 자동 이동

r1 수정:
- 매매 1건마다 고유 매직 번호(2001xxxxxx)로 Leg A/B 짝 구분
- 종목별 보유 세트 수 조회(open_set_count) → 중복 진입 차단에 사용
- 주문 결과(retcode) 확인: A 실패 시 B 미발주, B 실패 시 1회 재시도 후 경고
- 손절 버퍼(slBufferTicks)·최소 스탑 거리 보정 후 실제 진입가 기준으로 TP 재계산(RR 유지)
- 랏은 내림 처리, 최소 랏이 1% 리스크를 넘으면 진입 건너뜀
- Leg B 본절 이동은 Leg A가 익절(TP)로 청산된 경우에만
- MT5 서버 시간 → UTC 변환(자동 감지 또는 MT5_SERVER_UTC_OFFSET_HOURS)
- 평가금액(equity) 조회, 미연결 시 가짜 잔고 대신 None 반환
- 장 상태 점검(market_state: 거래 모드 + 틱 정지 시간), 시작 시 포지션 점검(position_summary)
- 주문 전 증거금 확인(order_calc_margin): 필요 증거금 > 여유 증거금 × maxMarginUsePct%면 진입 건너뜀
"""
import math
import os
import time
from datetime import datetime, timedelta, timezone
import pandas as pd

try:
    import MetaTrader5 as mt5
    MT5_OK = True
except ImportError:
    mt5 = None
    MT5_OK = False

MAGIC_BASE = 2001
MAGIC_MULT = 10 ** 6


def is_g1_magic(magic: int) -> bool:
    return magic // MAGIC_MULT == MAGIC_BASE


class HantecMT5Broker:
    def __init__(self, scfg: dict):
        self.scfg = scfg
        self.mode = os.getenv("EXECUTION_MODE", "DRY_RUN").upper()
        self.connected = False
        env_off = os.getenv("MT5_SERVER_UTC_OFFSET_HOURS", "").strip()
        self.fixed_offset_sec = int(float(env_off) * 3600) if env_off else None
        self.server_offset_sec = self.fixed_offset_sec
        self._be_done: set[int] = set()
        self._tick_seen: dict[str, tuple[int, float]] = {}  # 종목 → (마지막 틱 시각(서버), 그 틱이 바뀐 로컬 시각)

    # ------------------------------------------------------------------ 연결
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
            mt5.shutdown()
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

    # ------------------------------------------------------------------ 계좌
    def get_balance(self) -> float | None:
        if not self.ensure_connected():
            return None
        acc = mt5.account_info()
        return float(acc.balance) if acc else None

    def get_equity(self) -> float | None:
        if not self.ensure_connected():
            return None
        acc = mt5.account_info()
        return float(acc.equity) if acc else None

    def _g1_positions(self, symbol: str) -> list:
        return [p for p in (mt5.positions_get(symbol=symbol) or []) if is_g1_magic(p.magic)]

    def open_set_count(self, symbol: str) -> int:
        """G1이 연 2분할 세트(매직 번호 기준) 수"""
        if not self.ensure_connected():
            return 0
        return len({p.magic for p in self._g1_positions(symbol)})

    # ------------------------------------------------------------------ 장 상태·포지션 점검
    def market_state(self, symbol: str, max_tick_age_sec: int = 600) -> tuple[bool, str]:
        """거래 가능 여부. 심볼 거래 모드 + 틱 정지 시간(로컬 시계 기준, 서버 시간대와 무관)으로 판단"""
        if not self.ensure_connected():
            return False, "MT5 미연결"
        info = mt5.symbol_info(symbol)
        if not info:
            return False, "심볼 정보 없음"
        if info.trade_mode != getattr(mt5, "SYMBOL_TRADE_MODE_FULL", 4):
            return False, f"심볼 거래 제한(trade_mode={info.trade_mode})"
        tick = mt5.symbol_info_tick(symbol)
        if not tick or not tick.time:
            return False, "시세 없음"
        now = time.time()
        last = self._tick_seen.get(symbol)
        if last is None:  # 시작 직후: 틱이 실제로 움직이는 것을 한 번 본 뒤에 열림으로 판단
            self._tick_seen[symbol] = (tick.time, now)
            return False, "시세 움직임 확인 중"
        if tick.time != last[0]:
            self._tick_seen[symbol] = (tick.time, now)
            return True, ""
        idle = now - last[1]
        if idle > max_tick_age_sec:
            return False, f"시세 정지 {idle / 60:.0f}분 (장 마감·주말·휴장)"
        return True, ""

    def position_summary(self, symbol: str) -> dict:
        """G1 세트(매직별 Leg)와 G1이 아닌 포지션 수"""
        if not self.ensure_connected():
            return {"sets": {}, "others": 0}
        sets: dict[int, list[str]] = {}
        others = 0
        for p in (mt5.positions_get(symbol=symbol) or []):
            if is_g1_magic(p.magic):
                leg = "A" if "HANTEC_G1_A" in (p.comment or "") else ("B" if "HANTEC_G1_B" in (p.comment or "") else "?")
                sets.setdefault(p.magic, []).append(f"{leg}:{'BUY' if p.type == mt5.POSITION_TYPE_BUY else 'SELL'} {p.volume}@{p.price_open} SL={p.sl}")
            else:
                others += 1
        return {"sets": sets, "others": others}

    # ------------------------------------------------------------------ 시세
    def _update_server_offset(self, symbol: str):
        """MT5 봉 시각은 서버 시간 기준. 최신 틱 시각과 실제 UTC 차이로 시간대(정시 단위)를 추정"""
        if self.fixed_offset_sec is not None:
            return
        tick = mt5.symbol_info_tick(symbol)
        if not tick or not tick.time:
            return
        off_h = round((tick.time - time.time()) / 3600.0)
        if abs(off_h) <= 14:  # 주말 등 오래된 틱이면 이전 값 유지
            self.server_offset_sec = int(off_h * 3600)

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
        empty = (pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
        if not self.ensure_connected():
            return empty
        fb = self.scfg["windowControls"]["fetchBars"]
        fl = self.scfg["windowControls"]["hardMinimumFloors"]
        c_m5 = max(int(fb.get("M5", 500)), int(fl["minFetchM5"]))
        c_h1 = max(int(fb.get("H1", 240)), int(fl["minFetchH1"]))
        c_d1 = max(int(fb.get("D1", 90)), int(fl["minFetchD1"]))
        mt5.symbol_select(symbol, True)
        self._update_server_offset(symbol)
        if self.server_offset_sec is None:
            return empty  # 서버 시간대를 모르면 개장 박스·롤오버 정렬이 틀어지므로 분석하지 않음
        dfs = []
        for tf, cnt in [(mt5.TIMEFRAME_M5, c_m5), (mt5.TIMEFRAME_H1, c_h1), (mt5.TIMEFRAME_D1, c_d1)]:
            rates = mt5.copy_rates_from_pos(symbol, tf, 0, cnt)
            if rates is None or len(rates) == 0:
                dfs.append(pd.DataFrame())
                continue
            df = pd.DataFrame(rates)
            df["Datetime"] = pd.to_datetime(df["time"] - self.server_offset_sec, unit="s", utc=True)
            df = df.rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close", "tick_volume": "Volume"})
            dfs.append(df.set_index("Datetime")[["Open", "High", "Low", "Close", "Volume"]])
        return dfs[0], dfs[1], dfs[2]

    # ------------------------------------------------------------------ 주문
    def _send_market(self, symbol, side, volume, sl, tp, magic, leg, info, filling):
        tick = mt5.symbol_info_tick(symbol)
        price = tick.ask if side == "BUY" else tick.bid
        res = mt5.order_send({
            "action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": volume,
            "type": mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL,
            "price": round(price, info.digits), "sl": round(sl, info.digits), "tp": round(tp, info.digits),
            "deviation": 25, "magic": magic, "comment": f"HANTEC_G1_{leg}",
            "type_time": mt5.ORDER_TIME_GTC, "type_filling": filling,
        })
        ok = bool(res) and res.retcode == mt5.TRADE_RETCODE_DONE
        return {"leg": leg, "ok": ok, "retcode": res.retcode if res else -1,
                "comment": (res.comment if res else str(mt5.last_error())), "order": res.order if res else 0,
                "price": res.price if res and ok else None, "lot": volume}

    def open_split_order(self, symbol: str, side: str, entry_ref: float, sl_ref: float,
                         tp1_rr: float, tp2_rr: float, risk_pct: float) -> dict:
        """반환: {"status": ok|partial|failed|skipped|dry_run, "reason", "sl", "tp1", "tp2", "lot", "legs"}"""
        if self.mode == "DRY_RUN" or not self.ensure_connected():
            risk = abs(entry_ref - sl_ref)
            sgn = 1 if side == "BUY" else -1
            return {"status": "dry_run", "reason": "DRY_RUN 또는 MT5 미연결 — 주문 미발송",
                    "sl": round(sl_ref, 2), "tp1": round(entry_ref + sgn * risk * tp1_rr, 2),
                    "tp2": round(entry_ref + sgn * risk * tp2_rr, 2), "lot": None, "legs": []}

        def skip(reason):
            return {"status": "skipped", "reason": reason, "sl": None, "tp1": None, "tp2": None, "lot": None, "legs": []}

        spec = self.scfg["globalGuards"]["symbolSpecs"].get(symbol, {})
        info = mt5.symbol_info(symbol)
        if not info:
            return skip("심볼 정보 조회 실패")
        max_sp = spec.get("maxSpreadPoints", 120)
        if info.spread > max_sp:
            return skip(f"한텍 스프레드 상한 초과 ({info.spread} > {max_sp})")

        tick = mt5.symbol_info_tick(symbol)
        price = tick.ask if side == "BUY" else tick.bid
        tick_size = info.trade_tick_size or info.point
        sgn = 1 if side == "BUY" else -1

        # 손절 = 전봉 저/고점 ∓ 버퍼, 최소 스탑 거리 확보
        sl = sl_ref - sgn * int(spec.get("slBufferTicks", 0)) * tick_size
        if (price - sl) * sgn <= 0:
            return skip(f"손절가({sl:.{info.digits}f})가 현재가({price:.{info.digits}f})의 반대편에 있음")
        min_stop_dist = max(getattr(info, "trade_stops_level", 0) * info.point, info.point * 10)
        if abs(price - sl) < min_stop_dist:
            sl = price - sgn * min_stop_dist

        # 실제 진입가 기준 TP 재계산 (RR 유지)
        risk_dist = abs(price - sl)
        tp1 = price + sgn * risk_dist * tp1_rr
        tp2 = price + sgn * risk_dist * tp2_rr

        # 랏 계산: Leg A+B 합산 손실 = 잔고 × risk_pct, 내림 처리
        bal = self.get_balance()
        if not bal:
            return skip("잔고 조회 실패")
        risk_money = bal * (risk_pct / 100.0)
        tick_val = info.trade_tick_value or 1.0
        loss_per_lot = (risk_dist / tick_size) * tick_val
        step = info.volume_step or 0.01
        vmin, vmax = info.volume_min or 0.01, info.volume_max or 100.0
        leg_lot = math.floor(((risk_money / max(loss_per_lot, 1e-9)) / 2.0) / step + 1e-9) * step
        leg_lot = round(min(vmax, leg_lot), 6)
        if leg_lot < vmin:
            need_pct = (2 * vmin * loss_per_lot) / bal * 100.0
            msg = f"최소 랏({vmin}×2) 진입 시 위험 {need_pct:.2f}% > 허용 {risk_pct:.2f}%"
            if self.scfg["moneyManagement"].get("skipIfMinLotExceedsRisk", True):
                return skip(msg + " — 진입 건너뜀")
            leg_lot = vmin

        # 증거금 확인: A+B 필요 증거금이 여유 증거금 × maxMarginUsePct% 이내여야 진입
        otype = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL
        need = mt5.order_calc_margin(otype, symbol, round(leg_lot * 2, 6), price)
        acc = mt5.account_info()
        if need is None or acc is None:
            return skip(f"필요 증거금 계산 실패 ({mt5.last_error()}) — 진입 건너뜀")
        cap_pct = float(self.scfg["moneyManagement"].get("maxMarginUsePct", 50.0))
        allow = float(acc.margin_free) * cap_pct / 100.0
        if need > allow:
            return skip(f"증거금 부족: 필요 {need:,.2f} > 허용 {allow:,.2f} (여유 증거금 {acc.margin_free:,.2f}의 {cap_pct:g}%) — 진입 건너뜀")

        magic = MAGIC_BASE * MAGIC_MULT + int(time.time()) % MAGIC_MULT
        filling = self._detect_filling_mode(info)
        base = {"sl": round(sl, info.digits), "tp1": round(tp1, info.digits), "tp2": round(tp2, info.digits),
                "lot": leg_lot, "magic": magic}

        leg_a = self._send_market(symbol, side, leg_lot, sl, tp1, magic, "A", info, filling)
        if not leg_a["ok"]:
            return {**base, "status": "failed", "reason": f"Leg A 실패({leg_a['retcode']} {leg_a['comment']}) — Leg B 미발주", "legs": [leg_a]}
        leg_b = self._send_market(symbol, side, leg_lot, sl, tp2, magic, "B", info, filling)
        if not leg_b["ok"]:
            time.sleep(1)
            leg_b = self._send_market(symbol, side, leg_lot, sl, tp2, magic, "B", info, filling)
        if not leg_b["ok"]:
            return {**base, "status": "partial", "reason": f"Leg B 재시도 실패({leg_b['retcode']} {leg_b['comment']}) — Leg A 단독 보유", "legs": [leg_a, leg_b]}
        return {**base, "status": "ok", "reason": "", "legs": [leg_a, leg_b]}

    # ------------------------------------------------------------------ 본절
    def _leg_a_close_reason(self, b_pos):
        """같은 매직의 Leg A 청산 사유. 이력 미확보 시 None"""
        frm = datetime.fromtimestamp(b_pos.time, tz=timezone.utc) - timedelta(days=3)
        to = datetime.now(timezone.utc) + timedelta(days=2)
        deals = mt5.history_deals_get(frm, to) or []
        a_ids = {d.position_id for d in deals
                 if d.magic == b_pos.magic and d.entry == mt5.DEAL_ENTRY_IN and d.position_id != b_pos.ticket}
        if not a_ids:
            return None
        outs = [d for d in deals if d.position_id in a_ids and d.entry == mt5.DEAL_ENTRY_OUT]
        return outs[-1].reason if outs else None

    def check_and_move_breakeven(self, symbol: str, buffer_points: int = 5) -> list[str]:
        msgs = []
        if self.mode == "DRY_RUN" or not self.ensure_connected():
            return msgs
        positions = self._g1_positions(symbol)
        magics_with_a = {p.magic for p in positions if "HANTEC_G1_A" in (p.comment or "")}
        info = mt5.symbol_info(symbol)
        tick = mt5.symbol_info_tick(symbol)
        if not info or not tick:
            return msgs
        stops = getattr(info, "trade_stops_level", 0) * info.point
        for p in positions:
            if "HANTEC_G1_B" not in (p.comment or "") or p.magic in magics_with_a or p.magic in self._be_done:
                continue
            reason = self._leg_a_close_reason(p)
            if reason is None:
                continue  # 이력 확인 전 — 다음 주기에 재확인
            if reason != mt5.DEAL_REASON_TP:
                self._be_done.add(p.magic)
                msgs.append(f"{symbol} Leg A가 익절이 아닌 사유(reason={reason})로 청산 — Leg B 본절 이동 안 함")
                continue
            is_buy = p.type == mt5.POSITION_TYPE_BUY
            buf = max(buffer_points * info.point, stops)
            new_sl = round(p.price_open + buf if is_buy else p.price_open - buf, info.digits)
            if (is_buy and p.sl >= new_sl) or (not is_buy and 0 < p.sl <= new_sl):
                self._be_done.add(p.magic)
                continue
            # 현재가가 본절가 + 스탑 레벨 안쪽이면 서버가 거부하므로 다음 주기에 재시도
            if (is_buy and new_sl > tick.bid - stops) or (not is_buy and new_sl < tick.ask + stops):
                continue
            res = mt5.order_send({"action": mt5.TRADE_ACTION_SLTP, "position": p.ticket, "symbol": symbol, "sl": new_sl, "tp": p.tp})
            if res and res.retcode == mt5.TRADE_RETCODE_DONE:
                self._be_done.add(p.magic)
                msgs.append(f"{symbol} Leg A 익절 → Leg B 본절 이동 완료 (SL={new_sl})")
        return msgs
