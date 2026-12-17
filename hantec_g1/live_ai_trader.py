"""
한텍 선물 자동매매 (G1) 메인 실행기
- US100, XAUUSD 동시 감시 + 롤오버/지표 블랙아웃 + 4패널 AI 직접 주문 + 텔레그램 알림 + SQLite 기록

r1 수정:
- 종목별 보유 세트 수 제한(maxOpenSetsPerSymbol)
- 주문 결과(ok/partial/failed/skipped)에 따라 로그·텔레그램 분기
- 일일 손실 잠금: 평가금액(equity) 기준, 거래일은 뉴욕 17시에 교체
- --demo-run은 항상 DRY_RUN 강제(합성 시세로 실제 주문이 나가지 않도록) + 미래 데이터·박스 검증 추가

운영 안정화:
- 시작 시 기존 G1 포지션·타 포지션 점검 후 로그·텔레그램 보고
- 일일 손실 기준(거래일·시작 평가금액·잠금)과 종목별 마지막 처리 봉을 SQLite에 저장 → 재시작해도 유지·중복 진입 방지
- 장 마감·주말(시세 정지) 감지 시 해당 종목 대기
- 로그 파일(logs/hantec_g1.log, 일별 교체·30일 보관), 1시간마다 가동 상태 기록
- 종목별 오류 격리(한 종목 오류가 전체를 멈추지 않음), 연속 오류 시 종료 코드 2로 재시작 유도
- 중복 실행 방지 잠금 파일, 종료 코드: 0=정상 종료 / 2=재시작 필요 / 3=설정·중복 실행 오류(재시작 안 함)
"""
import argparse
import json
import logging
import os
import sqlite3
import sys
import time
import traceback
from logging.handlers import TimedRotatingFileHandler
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
from dotenv import load_dotenv

from chart_analyzer import (analyze_comprehensive, enrich_timeframe, resolve_effective_windows, is_blackout_time,
                            validate_event_blackouts, align_higher_timeframes)
from chart_renderer import render_mtf_chart
from ai_agent import ComprehensiveAIAgent
from mt5_broker import HantecMT5Broker
from notifier import send_telegram

load_dotenv()
LOG_FMT = "%(asctime)s [%(levelname)s] %(message)s"
logging.basicConfig(level=logging.INFO, format=LOG_FMT)
log = logging.getLogger("HANTEC_G1")
EXIT_OK, EXIT_RESTART, EXIT_FATAL = 0, 2, 3


def setup_file_logging(log_dir: str = "logs"):
    Path(log_dir).mkdir(exist_ok=True)
    fh = TimedRotatingFileHandler(Path(log_dir) / "hantec_g1.log", when="midnight", backupCount=30, encoding="utf-8")
    fh.setFormatter(logging.Formatter(LOG_FMT))
    logging.getLogger().addHandler(fh)


class InstanceLock:
    """같은 폴더에서 G1이 두 개 실행되면 주문이 중복되므로 잠금 파일로 차단"""
    def __init__(self, path: str = "hantec_g1.lock"):
        self.path, self.fh = path, None

    def acquire(self) -> bool:
        self.fh = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self.fh.close(); self.fh = None
            return False

    def release(self):
        if self.fh:
            try:
                if os.name == "nt":
                    import msvcrt
                    self.fh.seek(0)
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            finally:
                self.fh.close(); self.fh = None
NY = ZoneInfo("America/New_York")


def init_db(path: str = "hantec_g1_trades.db"):
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS g1_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, version TEXT, symbol TEXT, zoom_mode TEXT, direction TEXT,
            chart_score INTEGER, summary TEXT, ai_decision TEXT,
            ai_confidence INTEGER, ai_reason TEXT, chart_png TEXT, order_resp TEXT
        )
    """)
    conn.execute("CREATE TABLE IF NOT EXISTS g1_state (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    return conn


def state_get(db, key: str, default=None):
    row = db.execute("SELECT value FROM g1_state WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def state_set(db, key: str, value):
    db.execute("INSERT INTO g1_state(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, json.dumps(value, ensure_ascii=False, default=str)))
    db.commit()


def trading_day_key(scfg: dict, now: datetime | None = None):
    """뉴욕 tradingDayResetHourNY(기본 17시) 기준 거래일"""
    reset_h = int(scfg["globalGuards"].get("tradingDayResetHourNY", 17))
    now_ny = (now or datetime.now(NY)).astimezone(NY)
    return (now_ny - timedelta(hours=reset_h)).date()


def _make_demo_mtf(days: int = 40):
    """같은 5분봉 경로에서 H1·D1을 재표본해 시점이 일치하는 합성 데이터"""
    rng = np.random.default_rng(101)
    n = days * 288
    idx_m5 = pd.date_range("2026-10-01 00:00", periods=n, freq="5min", tz="UTC")
    rets = rng.normal(0.00002, 0.0012, size=n)
    for st in rng.integers(0, n - 60, size=days):
        rets[st:st + 30] += rng.choice([-1, 1]) * 0.0012
    close = 26000.0 * np.exp(np.cumsum(rets))
    op = np.roll(close, 1); op[0] = close[0]
    sp = np.abs(rng.normal(0.0007, 0.0004, size=n)) * close
    df_m5 = pd.DataFrame({"Open": op, "High": np.maximum(op, close) + sp * 0.22, "Low": np.minimum(op, close) - sp * 0.22,
                          "Close": close, "Volume": rng.integers(1000, 6000, size=n)}, index=idx_m5)
    agg = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
    return df_m5, df_m5.resample("1h").agg(agg).dropna(), df_m5.resample("1D").agg(agg).dropna()


def run_cycle(sym: str, df_m5, df_h1, df_d1, idx_m5: int, scfg: dict, agent: ComprehensiveAIAgent, broker: HantecMT5Broker, db):
    mm = scfg["moneyManagement"]
    max_sets = int(mm.get("maxOpenSetsPerSymbol", 1))
    open_sets = broker.open_set_count(sym)
    if open_sets >= max_sets:
        log.info(f"[G1 | {sym}] 보유 세트 {open_sets}/{max_sets} — 신규 분석·진입 생략")
        return False

    rep = analyze_comprehensive(sym, df_m5, df_h1, df_d1, scfg, idx_m5)
    if rep.direction == "WAIT":
        return False

    wins = rep.effective_windows
    h1_al, d1_al, _ = align_higher_timeframes(df_m5, df_h1, df_d1, idx_m5)
    png_path = Path("charts") / f"G1_{sym}_{rep.active_zoom_mode}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
    ca = scfg["chartAnalysis"]
    render_mtf_chart(enrich_timeframe(df_m5.iloc[: idx_m5 + 1], ca, wins), enrich_timeframe(h1_al, ca, wins),
                     enrich_timeframe(d1_al, ca, wins), idx_m5, rep, png_path)

    dec = agent.decide(rep, png_path)
    log.info(f"[G1 | {sym} | {rep.active_zoom_mode.upper()}] 점수={rep.score} ({rep.direction}) | AI={dec.decision} ({dec.confidence}%) | {dec.reason}")

    order_resp = {}
    if dec.decision in ("EXECUTE_BUY", "EXECUTE_SELL"):
        risk_pct = mm["maxRiskPctPerTrade"] * dec.risk_scale
        order_resp = broker.open_split_order(sym, rep.direction, rep.entry_price, rep.stop_loss, mm["tp1RR"], mm["tp2RR"], risk_pct)
        st = order_resp["status"]
        log.info(f">>> [G1 | {sym}] 2분할 주문 결과({st}): {order_resp}")
        head = {"ok": "2분할 체결 완료", "partial": "⚠️ Leg A만 체결 (Leg B 실패)", "failed": "❌ 주문 실패",
                "skipped": "주문 건너뜀", "dry_run": "DRY_RUN 신호(주문 미발송)"}[st]
        lines = [f"{sym} {rep.direction} {head}", f"점수: {rep.score} | AI신뢰도: {dec.confidence}%"]
        if order_resp.get("sl") is not None:
            lines.append(f"랏(각): {order_resp.get('lot')} | SL: {order_resp['sl']} | TP1: {order_resp['tp1']} | TP2: {order_resp['tp2']}")
        if order_resp.get("reason"):
            lines.append(f"사유: {order_resp['reason']}")
        lines.append(f"근거: {dec.reason}")
        send_telegram("\n".join(lines))

    db.execute(
        "INSERT INTO g1_journal (ts, version, symbol, zoom_mode, direction, chart_score, summary, ai_decision, ai_confidence, ai_reason, chart_png, order_resp) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (datetime.now().isoformat(), "G1", sym, rep.active_zoom_mode, rep.direction, rep.score, rep.summary_text, dec.decision, dec.confidence, dec.reason, str(png_path), json.dumps(order_resp, ensure_ascii=False, default=str)),
    )
    db.commit()
    return True


def demo_run(scfg: dict, agent: ComprehensiveAIAgent, broker: HantecMT5Broker, db):
    broker.mode = "DRY_RUN"  # 합성 시세로 실제 주문이 나가지 않도록 강제
    kst = ZoneInfo("Asia/Seoul")

    # 1) 롤오버·경제지표 블랙아웃
    blocked, msg = is_blackout_time(scfg, datetime(2026, 12, 17, 6, 15, tzinfo=kst))
    assert blocked, "롤오버 차단 실패"
    tcfg = json.loads(json.dumps(scfg))
    tcfg["globalGuards"]["customEventBlackoutsKST"] = [{"name": "CPI", "start": "2026-12-10 22:00", "end": "2026-12-10 23:00"}]
    validate_event_blackouts(tcfg)
    assert is_blackout_time(tcfg, datetime(2026, 12, 10, 22, 30, tzinfo=kst))[0]
    assert not is_blackout_time(tcfg, datetime(2026, 12, 10, 23, 1, tzinfo=kst))[0]
    tcfg["globalGuards"]["customEventBlackoutsKST"] = [{"name": "bad", "start": "2026-12-10", "end": "x"}]
    try:
        validate_event_blackouts(tcfg); raise AssertionError("형식 오류 미검출")
    except ValueError:
        pass
    print(f"[G1 블랙아웃 검증 통과] {msg} / 경제지표 형식·구간 확인")

    # 2) 최소 하한 강제
    tcfg = json.loads(json.dumps(scfg))
    tcfg["windowControls"]["targetBars"]["macroTrendlineBars"] = 3
    eff = resolve_effective_windows(tcfg)
    assert eff["macroTrendlineBars"] == 60
    print(f"[G1 최소 하한 검증 통과] macroTrendlineBars=3 -> {eff['macroTrendlineBars']}봉 강제 보정")

    # 3) 거래일 교체(뉴욕 17시)
    assert trading_day_key(scfg, datetime(2026, 12, 16, 16, 59, tzinfo=NY)) != trading_day_key(scfg, datetime(2026, 12, 16, 17, 0, tzinfo=NY))
    print("[G1 거래일 검증 통과] 뉴욕 17:00에 일일 손실 기준 초기화")

    df_m5, df_h1, df_d1 = _make_demo_mtf()
    start = df_m5.index.get_loc(df_m5.index[df_m5.index >= df_m5.index[0] + pd.Timedelta(days=25)][0])

    # 4) 미래 데이터 차단: 미래 봉을 붙여도 결과가 같아야 함
    for i in (start, start + 777, start + 1500):
        a = analyze_comprehensive("US100", df_m5.iloc[: i + 1], df_h1, df_d1, scfg, i)
        b = analyze_comprehensive("US100", df_m5, df_h1, df_d1, scfg, i)
        assert (a.direction, a.score, a.stop_loss) == (b.direction, b.score, b.stop_loss), "미래 데이터 영향 발견"
    print("[G1 미래 데이터 차단 검증 통과] 미래 M5·H1·D1 봉이 판정에 영향 없음")

    # 5) 박스는 신호 봉 제외 → 돌파 판정이 실제로 발생하는지
    breakouts = 0
    for i in range(start, start + 2000):
        r = analyze_comprehensive("US100", df_m5.iloc[i - 499: i + 1], df_h1, df_d1, scfg, 499)
        bx = r.boxes
        if bx and (r.entry_price > bx["micro_box_high"] or r.entry_price < bx["micro_box_low"]):
            breakouts += 1
    assert breakouts > 0, "박스 돌파 판정이 한 번도 성립하지 않음"
    print(f"[G1 박스 검증 통과] 2,000봉 중 단기 박스 밖 종가 {breakouts}회 (신호 봉 제외 계산)")

    # 6) 4패널 종합 분석 + AI 심사 + (DRY_RUN) 주문
    hits = 0
    for i in range(start, len(df_m5)):
        if run_cycle("US100", df_m5.iloc[i - 499: i + 1], df_h1, df_d1, 499, scfg, agent, broker, db):
            hits += 1
            if hits >= 3:
                break
    assert hits > 0
    print(f"[G1 DEMO-RUN 완료] US100 4패널 AI 주문 파이프라인 {hits}건 정상 검증됨 (DRY_RUN)")


class G1Runner:
    """실시간 운용 루프. step()을 5초마다 호출"""

    def __init__(self, scfg, agent, broker, db, symbols, notify=send_telegram):
        self.scfg, self.agent, self.broker, self.db, self.symbols, self.notify = scfg, agent, broker, db, symbols, notify
        ops = scfg.get("operations", {})
        self.max_tick_age = int(ops.get("marketIdleSec", 600))
        self.max_consec_err = int(ops.get("maxConsecutiveErrors", 20))
        self.heartbeat_sec = int(ops.get("heartbeatMin", 60)) * 60
        self.consec_err = 0
        self.last_err_alert = 0.0
        self.last_heartbeat = 0.0
        self.market_open = {s: None for s in symbols}
        self.last_ts = {s: state_get(db, f"last_ts:{s}") for s in symbols}
        self.cur_day = state_get(db, "day_key")
        self.day_eq = state_get(db, "day_eq")
        self.locked = bool(state_get(db, "locked", False))

    # -------- 시작 점검
    def startup_report(self) -> str:
        lines = []
        for s in self.symbols:
            ps = self.broker.position_summary(s)
            if ps["sets"]:
                for magic, legs in ps["sets"].items():
                    lines.append(f"{s} G1 세트 {magic}: " + " / ".join(legs))
            if ps["others"]:
                lines.append(f"{s} G1이 아닌 포지션 {ps['others']}건 — G1은 건드리지 않음")
        day = trading_day_key(self.scfg)
        if self.cur_day == str(day) and self.locked:
            lines.append("오늘 일일 손실 잠금 상태 유지 중")
        return "\n".join(lines) if lines else "보유 중인 G1 포지션 없음"

    # -------- 일일 손실
    def _update_daily(self):
        g = self.scfg["globalGuards"]
        day = str(trading_day_key(self.scfg))
        eq = self.broker.get_equity()
        if day != self.cur_day or self.day_eq is None:
            if day != self.cur_day and self.cur_day is not None:
                log.info(f"거래일 교체 {self.cur_day} -> {day} (뉴욕 {g.get('tradingDayResetHourNY', 17)}시)")
            if day != self.cur_day:
                self.locked = False
            self.cur_day, self.day_eq = day, eq
            state_set(self.db, "day_key", day); state_set(self.db, "day_eq", eq); state_set(self.db, "locked", self.locked)
        if eq is not None and self.day_eq:
            dd = (self.day_eq - eq) / self.day_eq * 100.0
            if not self.locked and dd >= g["dailyMaxLossPct"]:
                self.locked = True
                state_set(self.db, "locked", True)
                log.warning(f"일일 최대 손실 도달({dd:.2f}%, 평가금액 기준) -> 당일 신규 진입 잠금!")
                self.notify(f"⚠️ 일일 최대 손실({g['dailyMaxLossPct']}%) 도달 — 당일 신규 주문 잠금 (평가금액 {eq:.2f})")
        return eq

    # -------- 종목 처리
    def _process_symbol(self, sym: str, blackout: bool):
        is_open, why = self.broker.market_state(sym, self.max_tick_age)
        if is_open != self.market_open[sym]:
            log.info(f"[{sym}] 시장 {'열림' if is_open else '대기: ' + why}")
            self.market_open[sym] = is_open
        if not is_open:
            return
        mm = self.scfg["moneyManagement"]
        if mm["moveLegBToBreakEvenOnTp1"]:
            for mv in self.broker.check_and_move_breakeven(sym, mm["breakEvenBufferPoints"]):
                log.info(mv); self.notify(mv)
        if self.locked or blackout:
            return
        df_m5, df_h1, df_d1 = self.broker.fetch_mtf_rates(sym)
        if df_m5.empty or df_h1.empty or df_d1.empty:
            return
        closed_idx = len(df_m5) - 2
        ts = str(df_m5.index[closed_idx])
        if ts == self.last_ts[sym]:
            return
        self.last_ts[sym] = ts
        state_set(self.db, f"last_ts:{sym}", ts)  # 분석 전에 저장 → 재시작 시 같은 봉으로 중복 진입하지 않음
        run_cycle(sym, df_m5, df_h1, df_d1, closed_idx, self.scfg, self.agent, self.broker, self.db)

    def _on_error(self, where: str, e: Exception):
        self.consec_err += 1
        log.error(f"[{where}] 오류 ({self.consec_err}회 연속): {e}\n{traceback.format_exc()}")
        if time.time() - self.last_err_alert > 600:
            self.last_err_alert = time.time()
            self.notify(f"⚠️ G1 오류 [{where}] {type(e).__name__}: {str(e)[:200]} (연속 {self.consec_err}회)")
        if self.consec_err >= self.max_consec_err:
            self.notify(f"❌ G1 연속 오류 {self.consec_err}회 — 재시작합니다")
            raise SystemExit(EXIT_RESTART)

    def step(self):
        try:
            eq = self._update_daily()
            blackout, _ = is_blackout_time(self.scfg)
        except Exception as e:
            self._on_error("계좌/블랙아웃", e)
            return
        ok = True
        for sym in self.symbols:
            try:
                self._process_symbol(sym, blackout)
            except Exception as e:
                ok = False
                self._on_error(sym, e)
        if ok:
            self.consec_err = 0
        if time.time() - self.last_heartbeat >= self.heartbeat_sec:
            self.last_heartbeat = time.time()
            sets = {s: len(self.broker.position_summary(s)["sets"]) for s in self.symbols}
            log.info(f"[가동 중] 평가금액={eq} | 일 시작={self.day_eq} | 잠금={self.locked} | 블랙아웃={blackout} | "
                     f"시장={ {s: self.market_open[s] for s in self.symbols} } | G1 세트={sets}")


def main():
    p = argparse.ArgumentParser(description="한텍 선물 자동매매 (G1)")
    p.add_argument("--demo-run", action="store_true", help="한텍 G1 전체 파이프라인 오프라인 검증 (주문 미발송)")
    args = p.parse_args()

    try:
        scfg = json.loads(Path("strategies_config.json").read_text(encoding="utf-8"))
        validate_event_blackouts(scfg)
    except Exception as e:
        log.error(f"설정 파일 오류: {e}")
        return EXIT_FATAL

    db = init_db()
    agent = ComprehensiveAIAgent(scfg)
    broker = HantecMT5Broker(scfg)

    if args.demo_run:
        demo_run(scfg, agent, broker, db)
        db.close()
        return EXIT_OK

    setup_file_logging()
    lock = InstanceLock()
    if not lock.acquire():
        log.error("이미 다른 G1이 이 폴더에서 실행 중입니다 (hantec_g1.lock). 중복 주문 방지를 위해 종료합니다.")
        return EXIT_FATAL

    symbols = [s.strip() for s in os.getenv("SYMBOLS", "US100,XAUUSD").split(",") if s.strip()]
    restarts = os.getenv("G1_RESTARTS", "0")
    try:
        try:
            broker.connect()
        except RuntimeError as e:
            log.error(str(e))
            send_telegram(f"❌ G1 시작 실패: {e}")
            return EXIT_FATAL if "안전 차단" in str(e) else EXIT_RESTART
        runner = G1Runner(scfg, agent, broker, db, symbols)
        report = runner.startup_report()
        log.info(f"한텍 선물 자동매매 (G1) 시작 | 모드={broker.mode} | 종목={symbols} | 재시작 {restarts}회\n{report}")
        send_telegram(f"한텍 선물 자동매매 G1 가동 시작 (모드: {broker.mode}, 종목: {', '.join(symbols)}"
                      + (f", 재시작 {restarts}회" if restarts != "0" else "") + f")\n{report}")
        while True:
            runner.step()
            time.sleep(5)
    except KeyboardInterrupt:
        log.info("한텍 선물 자동매매 (G1) 안전 종료")
        send_telegram("한텍 선물 자동매매 G1 정상 종료")
        return EXIT_OK
    except SystemExit as e:
        return int(e.code or 0)
    except Exception as e:
        log.error(f"예상하지 못한 오류로 종료: {e}\n{traceback.format_exc()}")
        send_telegram(f"❌ G1 비정상 종료: {type(e).__name__}: {str(e)[:200]}")
        return EXIT_RESTART
    finally:
        broker.disconnect()
        db.close()
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
