"""라이브(드라이런 포함) 매매 엔진. 한 번의 run_once() 가 한 사이클이다."""
from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime

import pandas as pd

from .broker import Broker, BrokerError, Position
from .config import BotConfig, SymbolConfig
from .indicators import atr
from .notify import Notifier, TradeLog
from .sessions import in_session
from .sizing import risk_based_volume
from .strategies import Strategy, make_strategy

log = logging.getLogger(__name__)

DIR_NAME = {1: "매수", -1: "매도"}
APPEAR_TIMEOUT = 60.0  # 성공한 진입 주문의 포지션이 목록에 나타나기를 기다리는 시간(초)


def fmt_price(x: float) -> str:
    return f"{x:.5f}".rstrip("0").rstrip(".")


def valid_atr(value: float) -> bool:
    """비상 손절 계산에 쓸 수 있는 ATR 인가 (NaN, 무한대, 0 이하는 불가)."""
    return math.isfinite(value) and value > 0


def stop_price(price: float, direction: int, atr_value: float, mult: float) -> float | None:
    """비상 손절가. 유효한 손절가(양수이고 매수는 진입가 아래, 매도는 위)가 안 나오면 None."""
    if not valid_atr(atr_value):
        return None
    sl = price - direction * atr_value * mult
    if not math.isfinite(sl) or sl <= 0 or (price - sl) * direction <= 0:
        return None
    return sl


@dataclass
class UnlistedEntry:
    """진입 주문을 보냈으나 포지션 목록에서 아직 확인하지 못한 것."""

    pos: Position  # 티켓을 모르면 ticket=0
    confirmed: bool = False  # 성공 응답을 받았는가 (거부·무응답·예외는 체결 여부를 모른다)
    missing_since: float | None = None  # 연달아 성공한 조회에서 처음 안 보인 시각
    exit_strategy: str = ""  # 티켓을 모르는 동안 반대 신호를 낸 전략


class RiskManager:
    """일일 최대손실 도달 시 그날은 신규 진입을 멈춘다."""

    def __init__(self, daily_max_loss_pct: float):
        self.daily_max_loss_pct = daily_max_loss_pct
        self.halted_day: date | None = None

    def is_halted(self, broker: Broker, ref_symbol: str) -> tuple[bool, bool, float, float]:
        """(정지 여부, 이번에 새로 정지됐는지, 오늘 손익, 시작 잔고)"""
        day, pnl, start_balance = broker.daily_pnl(ref_symbol)
        if self.halted_day == day:
            return True, False, pnl, start_balance
        if self.daily_max_loss_pct > 0 and start_balance > 0:
            if -pnl >= start_balance * self.daily_max_loss_pct / 100:
                self.halted_day = day
                return True, True, pnl, start_balance
        return False, False, pnl, start_balance


class Engine:
    def __init__(
        self,
        cfg: BotConfig,
        broker: Broker,
        notifier: Notifier,
        trade_log: TradeLog,
        strategies: dict[str, dict[str, Strategy]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.cfg = cfg
        self.broker = broker
        self.notifier = notifier
        self.trade_log = trade_log
        self.clock = clock
        self.strategies = strategies or {
            sc.key: {name: make_strategy(name, cfg.params_for(sc, name)) for name in sc.strategies}
            for sc in cfg.symbols
        }
        self.risk = RiskManager(cfg.risk.daily_max_loss_pct)
        self.last_bar: dict[str, pd.Timestamp] = {}
        self.known_positions: dict[int, Position] = {}
        self.active_symbols: dict[str, str] = {}
        # 반대 신호 청산이 끝나지 않은 포지션: 티켓 → (포지션, 전략, 종목 key). 성공할 때까지 사이클마다 재시도.
        # 조회가 잠깐 비어도 재시도를 잃지 않게, 안 보인다고 지우지 않는다. 조회에 있는 티켓만 청산하므로 안전하다.
        self.pending_exits: dict[int, tuple[Position, str, str]] = {}
        self._close_tried: set[int] = set()  # 이번 사이클에 청산을 시도한 티켓 (한 사이클에 한 번만)
        # 종목 key → 포지션을 아직 확인하지 못한 진입 주문. 보이거나 기다릴 시간이 지날 때까지 그 종목의 진입만 보류한다
        self.unlisted: dict[str, UnlistedEntry] = {}
        self._seen: set[int] = set()  # 지금까지 목록에서 봤거나 주문 응답으로 받은 티켓
        self._last_checked: float | None = None  # 사이클 첫 포지션 조회에 마지막으로 성공한 시각
        self._ordered: set[str] = set()  # 이번 사이클에 진입 주문을 보낸 종목 key (결과와 무관)
        self._last_halted = False  # 마지막으로 손익 확인에 성공했을 때 한도 정지 상태였는가

    # ------------------------------------------------------------------
    def run_once(self) -> None:
        self._close_tried.clear()
        self._ordered.clear()

        # 1) 드라이런 비상손절 처리 / 실서버에서 사라진 포지션 감지
        for ev in self.broker.check_stops():
            self._listed([ev.position])
            self.known_positions.pop(ev.position.ticket, None)
            self._record("stop", ev.position, ev.price, ev.position.comment, "비상손절", ev.profit)
        current = {p.ticket: p for p in self._positions()}
        self._expire_unlisted()
        waiting = {h.pos.ticket for h in self.unlisted.values()}
        for ticket, p in list(self.known_positions.items()):
            if ticket not in current and ticket not in waiting:
                self._record("closed_by_server", p, None, p.comment, "서버측 청산(비상손절 등 추정)", None)
                self.known_positions.pop(ticket)
        self.known_positions.update(current)

        # 끝나지 않은 반대 신호 청산 재시도. 시세·손익 조회 실패에 막히지 않게 먼저 한다
        for p in current.values():
            if p.ticket in self.pending_exits:
                old, name, key = self.pending_exits[p.ticket]
                if (p.symbol, p.direction) == (old.symbol, old.direction):
                    self._close(p, name, "반대 신호", key=key)

        # 2) 일일 손실 한도. 손익을 모르면 진입만 막고 청산은 계속한다
        close_all = self.cfg.risk.close_all_on_daily_limit
        entry_block = ""  # 신규 진입을 막는 이유
        reopen = True  # 롤오버 재진입 허용
        try:
            halted, newly, pnl, start_bal = self.risk.is_halted(self.broker, self._ref_symbol())
        except Exception as exc:
            log.exception("오늘 손익 조회 실패")
            self._notify_error(f"오늘 손익을 확인할 수 없어 신규 진입을 하지 않습니다: {exc}")
            entry_block, reopen = "오늘 손익을 확인할 수 없어", not close_all
        else:
            self._last_halted = halted
            if halted:
                entry_block, reopen = "일일손실 한도로", not close_all
            if newly:
                self.notifier.send(
                    f"일일 최대손실 도달: 오늘 손익 {pnl:,.2f} / 시작잔고 {start_bal:,.2f} "
                    f"({self.cfg.risk.daily_max_loss_pct}%). 오늘 신규 진입 중단"
                )
        if close_all and self._last_halted:  # 정지된 날에는 남은 포지션이 없어질 때까지 사이클마다
            for p in current.values():  # 다시 조회하지 않는다. 위에서 이미 시도한 티켓은 _close 가 건너뛴다
                self._close(p, p.comment, "일일손실한도 전량청산")

        # 3) 종목별 처리
        for sc in self.cfg.symbols:
            try:
                self._process_symbol(sc, entry_block, reopen)
            except Exception as exc:
                log.exception("[%s] 처리 중 오류", sc.key)
                self._notify_error(f"[{sc.key}] 오류: {exc}")

    # ------------------------------------------------------------------
    def _positions(self) -> list[Position]:
        """봇 포지션 조회. 목록에 나타난 새 포지션은 대기에서 뺀다. 실패하면 대기 시간을 처음부터 다시 잰다."""
        try:
            positions = self.broker.positions(self.cfg.magic)
        except Exception:
            for hold in self.unlisted.values():
                hold.missing_since = None
            raise
        self._listed(positions)
        return positions

    def _listed(self, positions: list[Position]) -> None:
        for key, hold in list(self.unlisted.items()):
            w = hold.pos
            for p in positions:
                # 티켓을 모르면 종목과 방향이 같고 지금까지 목록에 없던 포지션을 이 주문의 것으로 본다
                if p.ticket == w.ticket if w.ticket else (
                    (p.symbol, p.direction) == (w.symbol, w.direction) and p.ticket not in self._seen
                ):
                    del self.unlisted[key]
                    self.known_positions[p.ticket] = p
                    if hold.exit_strategy:  # 기다리는 동안 난 반대 신호를 실제 티켓으로 이어간다
                        self.pending_exits[p.ticket] = (p, hold.exit_strategy, key)
                    if not hold.confirmed:
                        log.warning("[%s] 결과를 몰랐던 진입 주문의 포지션 확인: %s #%s", key, p.symbol, p.ticket)
                    break
        self._seen.update(p.ticket for p in positions)

    def _expire_unlisted(self) -> None:
        """사이클 첫 포지션 조회에 성공한 뒤에만 부른다. 연달아 성공한 조회에서 너무 오래 안 보이면 보류를 푼다."""
        now = self.clock()
        # 재접속 실패 등으로 사이클이 통째로 빠진 동안에는 조회가 없었으므로 그 시간을 세지 않는다
        gap = self._last_checked is None or now - self._last_checked > max(30.0, 3 * self.cfg.poll_seconds)
        self._last_checked = now
        for key, hold in list(self.unlisted.items()):
            if hold.missing_since is None or gap:
                hold.missing_since = now
            if now - hold.missing_since <= APPEAR_TIMEOUT:
                continue
            del self.unlisted[key]
            p = hold.pos
            if not hold.confirmed:  # 거부됐거나 체결되지 않은 주문. 포지션이 있었다고 볼 근거가 없다
                log.info("[%s] 결과를 몰랐던 진입 주문의 포지션이 %.0f초 넘게 안 보여 진입 보류를 풉니다", key, APPEAR_TIMEOUT)
                continue
            self.known_positions.pop(p.ticket, None)
            self._record(
                "closed_by_server", p, None, p.comment,
                f"서버측 청산(비상손절 등 추정). 진입 뒤 {APPEAR_TIMEOUT:.0f}초 넘게 포지션 목록에 안 보여 진입 보류를 풉니다. "
                "MT5 에서 직접 확인하세요", None, key=key,
            )

    def _unlisted_for(self, sc: SymbolConfig, symbol: str) -> UnlistedEntry | None:
        return next((h for h in self.unlisted.values() if sc.owns_symbol(h.pos.symbol, symbol)), None)

    def _ref_symbol(self) -> str:
        sc = self.cfg.symbols[0]
        if sc.key not in self.active_symbols:
            self.active_symbols[sc.key] = self.broker.resolve_symbol(sc)
        return self.active_symbols[sc.key]

    def _process_symbol(self, sc: SymbolConfig, entry_block: str, reopen: bool) -> None:
        symbol = self.broker.resolve_symbol(sc)
        prev_active = self.active_symbols.get(sc.key)
        self.active_symbols[sc.key] = symbol
        if prev_active and prev_active != symbol:
            self.notifier.send(f"[{sc.key}] 활성 월물 변경: {prev_active} → {symbol}")

        # 새 월물의 봉이 모자라거나 조회에 실패해도 이전 월물은 청산되도록 시세 조회보다 먼저 한다
        if sc.is_futures:
            self._roll_over(sc, symbol, reopen=sc.roll_reopen and reopen)

        strategies = self.strategies[sc.key]
        warmup = max(s.warmup_bars() for s in strategies.values())
        df = self.broker.get_rates(symbol, sc.timeframe, sc.history_bars)
        if len(df) < warmup:
            log.warning("[%s] 봉 개수 부족 %d < %d", sc.key, len(df), warmup)
            return
        htf = (
            self.broker.get_rates(symbol, sc.htf_timeframe, sc.htf_history_bars)
            if sc.htf_timeframe
            else None
        )

        mine = [p for p in self._positions() if sc.owns_symbol(p.symbol, symbol)]
        hold = self._unlisted_for(sc, symbol)
        waiting = hold.pos if hold else None  # 진입 주문을 보냈으나 목록에 아직 없는 포지션

        # 새 봉이 완성됐을 때만 신호 판단
        bar_time = df.index[-1]
        if self.last_bar.get(sc.key) == bar_time:
            return
        self.last_bar[sc.key] = bar_time

        signals = {
            name: s.compute(df, htf, sc.timeframe, sc.htf_timeframe).iloc[-1]
            for name, s in strategies.items()
        }
        log.info(
            "[%s] %s 봉 %s 신호 %s", sc.key, symbol, bar_time,
            {n: int(sig["entry"]) for n, sig in signals.items()},
        )

        pos = next((p for p in mine if p.symbol == symbol), None)
        old_contracts = [p for p in mine if p.symbol != symbol]  # 롤오버 청산이 아직 안 된 이전 월물

        # 반대 신호 청산. 이전 월물은 이 표시가 있으면 늦게 청산돼도 재진입하지 않는다
        for p in old_contracts + [p for p in (pos, waiting) if p is not None]:
            name = p.comment if p.comment in signals else sc.strategies[0]
            sig = signals[name]
            if (p.direction > 0 and bool(sig["exit_long"])) or (p.direction < 0 and bool(sig["exit_short"])):
                # 목록에 없는 포지션은 지금 닫을 수 없으므로 대기 목록에 넣어, 나타나는 사이클에 청산한다
                if p is waiting and not p.ticket:
                    hold.exit_strategy = name  # 티켓을 알게 되면 대기 목록에 넣는다
                elif p is waiting or not self._close(p, name, "반대 신호", key=sc.key):
                    self.pending_exits[p.ticket] = (p, name, sc.key)
                elif p is pos:
                    pos = None

        # 신규 진입 (종목당 1포지션). 이전 월물이나 청산이 끝나지 않은 포지션이 있으면 진입하지 않는다
        if pos is not None:
            return
        if old_contracts or any(p.ticket in self.pending_exits for p in mine):
            log.info("[%s] 청산되지 않은 포지션이 있어 진입 보류", sc.key)
            return
        if waiting is not None or sc.key in self._ordered:
            log.info("[%s] 방금 보낸 진입 주문의 포지션을 확인하기 전이라 진입 보류", sc.key)
            return
        if entry_block:
            log.info("[%s] %s 진입 보류", sc.key, entry_block)
            return
        if not self._in_session(sc, symbol):
            if any(int(sig["entry"]) != 0 for sig in signals.values()):
                log.info("[%s] 매매 시간대(%s, %s) 밖이라 진입 보류", sc.key, sc.sessions, sc.session_timezone)
            return
        for name in sc.strategies:
            sig = signals[name]
            direction = int(sig["entry"])
            if direction == 0:
                continue
            if not valid_atr(float(sig["atr"])):
                self._notify_error(
                    f"[{sc.key}] {name} {DIR_NAME[direction]} 신호 있으나 ATR({sig['atr']})이 유효하지 않아 진입 보류"
                )
                continue
            if sc.max_spread_points > 0:
                spread = self.broker.spread_points(symbol)
                if spread > sc.max_spread_points:
                    self.notifier.send(
                        f"[{sc.key}] {name} {DIR_NAME[direction]} 신호 있으나 스프레드 {spread:.0f}pt "
                        f"> {sc.max_spread_points:.0f}pt 로 보류"
                    )
                    return
            self._open(sc, symbol, direction, float(sig["atr"]), name, "진입 신호")
            return

    def _roll_over(self, sc: SymbolConfig, symbol: str, reopen: bool) -> None:
        """선물 롤오버: 이전 월물 포지션을 청산하고 (옵션) 새 월물로 같은 방향 재진입."""
        def held() -> list[Position]:
            return [p for p in self._positions() if sc.owns_symbol(p.symbol, symbol)]

        closed = []
        for p in [p for p in held() if p.symbol != symbol]:
            exiting = p.ticket in self.pending_exits  # 반대 신호가 난 포지션은 청산만 하고 재진입하지 않는다
            if self._close(p, p.comment, f"롤오버 청산 → {symbol}", key=sc.key) and not exiting:
                closed.append(p)
        if not closed or not reopen:
            return
        try:
            remaining = held()
        except Exception as exc:  # 남은 포지션을 모르므로 이번 사이클은 이 종목을 더 처리하지 않는다
            raise BrokerError(f"보유 포지션을 확인할 수 없어 {symbol} 롤오버 재진입을 하지 않습니다: {exc}") from exc
        if remaining:
            what = "이전 월물" if any(p.symbol != symbol for p in remaining) else "새 월물"
            self._notify_error(f"[{sc.key}] {what} 포지션이 있어 {symbol} 롤오버 재진입을 하지 않습니다")
            return
        if self._unlisted_for(sc, symbol) is not None:
            self._notify_error(f"[{sc.key}] 앞서 진입한 포지션을 확인하기 전이라 {symbol} 롤오버 재진입을 하지 않습니다")
            return
        try:
            df = self.broker.get_rates(symbol, sc.timeframe, sc.history_bars)
            a = float(atr(df, self.cfg.risk.sl_atr_period).iloc[-1])
        except Exception as exc:
            log.exception("[%s] 롤오버 재진입용 시세 조회 실패", sc.key)
            self._notify_error(f"[{sc.key}] {symbol} 손절가를 계산할 수 없어 롤오버 재진입을 하지 않습니다: {exc}")
            return
        if len(closed) > 1:
            self._notify_error(f"[{sc.key}] 이전 월물 포지션 {len(closed)}개 중 1개만 {symbol} 로 재진입합니다 (종목당 1포지션)")
        p = closed[0]
        try:
            self._open(sc, symbol, p.direction, a, p.comment or sc.strategies[0], "롤오버 재진입", volume=p.volume)
        except Exception as exc:
            if sc.key not in self._ordered:  # 주문을 보내기 전의 오류
                raise
            # 체결됐을 수 있다. 신규 진입만 막고(_ordered) 이 종목의 나머지 처리는 계속한다
            log.exception("[%s] 롤오버 재진입 주문 중 오류", sc.key)
            self._notify_error(f"[{sc.key}] {symbol} 롤오버 재진입 주문 결과를 알 수 없습니다. MT5 에서 확인하세요: {exc}")

    # ------------------------------------------------------------------
    def _in_session(self, sc: SymbolConfig, symbol: str) -> bool:
        windows = sc.session_windows
        if not windows:
            return True
        if sc.session_timezone == "server":
            now = self.broker.server_now(symbol)
        else:
            from zoneinfo import ZoneInfo

            now = datetime.now(ZoneInfo(sc.session_timezone))
        return in_session(now, windows)

    def _volume(self, sc: SymbolConfig, symbol: str, direction: int, price: float, sl: float) -> float:
        """주문 수량. risk_pct 모드에서 최소 수량으로도 위험 한도를 넘으면 0."""
        risk = self.cfg.risk
        if risk.sizing != "risk_pct":
            return sc.lot
        loss_per_lot = abs(self.broker.calc_profit(symbol, direction, 1.0, price, sl))
        vmin, vstep, vmax = self.broker.volume_limits(symbol)
        balance = self.broker.account_balance()
        volume = risk_based_volume(balance, risk.risk_per_trade_pct, loss_per_lot, vmin, vstep, vmax, sc.max_lot)
        if volume <= 0:
            self.notifier.send(
                f"[{sc.key}] {symbol} {DIR_NAME[direction]} 진입 보류: 최소 수량 {vmin}랏의 손절 손실 "
                f"{loss_per_lot * vmin:,.2f} 이 위험 한도 {balance * risk.risk_per_trade_pct / 100:,.2f} "
                f"(잔고의 {risk.risk_per_trade_pct}%) 를 넘습니다"
            )
        else:
            log.info(
                "[%s] 수량 %.4g랏 = 잔고 %.2f x %.2f%% / 1랏 손절손실 %.2f",
                sc.key, volume, balance, risk.risk_per_trade_pct, loss_per_lot,
            )
        return volume

    def _open(self, sc: SymbolConfig, symbol: str, direction: int, atr_value: float,
              strategy: str, reason: str, volume: float | None = None) -> bool:
        tick = self.broker.get_tick(symbol)
        price = tick.ask if direction > 0 else tick.bid
        sl = stop_price(price, direction, atr_value, self.cfg.risk.sl_atr_mult)
        if sl is None:
            self._notify_error(
                f"[{sc.key}] {symbol} {DIR_NAME[direction]} {reason} 보류: 유효한 손절가를 계산할 수 없습니다 (ATR {atr_value})"
            )
            return False
        if volume is None:  # 롤오버 재진입은 기존 수량 유지
            volume = self._volume(sc, symbol, direction, price, sl)
            if volume <= 0:
                return False
        self._ordered.add(sc.key)
        # 거부·무응답·예외여도 체결됐을 수 있으므로 보내기 전에 보류를 건다
        hold = UnlistedEntry(Position(0, symbol, direction, volume, price, sl, 0.0, strategy))
        self.unlisted[sc.key] = hold
        res = self.broker.open_position(symbol, direction, volume, sl, self.cfg.magic, strategy)
        if not res.ok:
            self._notify_error(f"[{sc.key}] {symbol} {DIR_NAME[direction]} 진입 실패: {res.message}")
            return False
        pos = Position(res.ticket or 0, symbol, direction, res.volume or volume,
                       res.price or price, res.sl or sl, 0.0, strategy)
        if res.ticket:
            self.known_positions[res.ticket] = pos
            self._seen.add(res.ticket)
        hold.pos, hold.confirmed = pos, True
        self._record("open", pos, pos.price_open, strategy, reason, None, key=sc.key)
        return True

    def _close(self, pos: Position, strategy: str, reason: str, key: str = "") -> bool:
        """청산을 한 번 시도한다. 다 닫혔으면 True. 거부·예외·일부 체결이면 False (예외를 내지 않는다)."""
        if pos.ticket in self._close_tried:
            return False
        self._close_tried.add(pos.ticket)
        try:
            res = self.broker.close_position(pos, self.cfg.magic, f"{strategy} exit")
        except Exception as exc:
            log.exception("%s 청산 중 오류(#%s)", pos.symbol, pos.ticket)
            self._notify_error(f"{pos.symbol} 청산 실패(#{pos.ticket}): {exc}")
            return False
        if not res.ok:
            self._notify_error(f"{pos.symbol} 청산 실패(#{pos.ticket}): {res.message}")
            return False
        if res.volume and res.volume < pos.volume - 1e-9:  # 일부만 체결: 나머지는 아직 보유 중
            part = replace(pos, volume=res.volume, profit=pos.profit * res.volume / pos.volume)
            self._record("close", part, res.price, strategy, f"{reason} (일부 체결)", part.profit, key=key)
            return False
        self.known_positions.pop(pos.ticket, None)
        self.pending_exits.pop(pos.ticket, None)
        self._record("close", pos, res.price, strategy, reason, pos.profit, key=key)
        return True

    def _key_for(self, symbol: str) -> str:
        """포지션 종목명 → 설정의 key (선물은 이전 월물 포함). 설정에 없는 종목이면 빈칸."""
        def active(sc: SymbolConfig) -> str:
            return self.active_symbols.get(sc.key) or sc.symbol or ""

        for sc in self.cfg.symbols:
            if symbol == active(sc):
                return sc.key
        owners = [sc for sc in self.cfg.symbols if sc.owns_symbol(symbol, active(sc))]
        # root 가 겹치면(예: GC, GCX) 더 길게 일치하는 쪽
        return max(owners, key=lambda sc: len(sc.root or "")).key if owners else ""

    def _server_time(self, symbol: str) -> str:
        """기록용 브로커 서버 시각. 조회하지 못하면 빈칸."""
        try:
            now = self.broker.server_now(symbol)
            if now.year <= 1970:  # MT5 는 받은 호가가 없으면 시각을 0 으로 준다
                return ""
            return now.isoformat(timespec="seconds")
        except Exception as exc:
            log.warning("%s 서버 시각 조회 실패, 기록의 server_time 을 비웁니다: %s", symbol, exc)
            return ""

    def _record(self, action, pos: Position, price, strategy, reason, profit, key: str = "") -> None:
        row = dict(
            key=key or self._key_for(pos.symbol), symbol=pos.symbol, action=action,
            direction=DIR_NAME.get(pos.direction, pos.direction),
            volume=pos.volume, price=price, sl=pos.sl, strategy=strategy, reason=reason,
            ticket=pos.ticket, profit=profit, server_time=self._server_time(pos.symbol),
        )
        try:
            self.trade_log.write(**row)
        except Exception as exc:  # 기록 실패(파일 잠김, 디스크 등)가 매매를 막으면 안 됨
            log.exception("거래 기록 실패, 기록하지 못한 행: %s", row)
            self._notify_error(f"거래 기록 실패: {exc}")
        label = {"open": "진입", "close": "청산", "stop": "손절", "closed_by_server": "종료"}.get(action, action)
        text = f"{label} {pos.symbol} {DIR_NAME.get(pos.direction, '')} {pos.volume}랏"
        if price is not None:
            text += f" @ {fmt_price(price)}"
        if action == "open":
            text += f" (SL {fmt_price(pos.sl)})"
        if profit is not None:
            text += f" 손익 {profit:,.2f}"
        text += f" [{strategy}] {reason}"
        self.notifier.send(text)

    def _notify_error(self, text: str) -> None:
        self.notifier.send(text, dedupe=True)
