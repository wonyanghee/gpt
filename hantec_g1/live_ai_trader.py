"""
한텍 선물 자동매매 (G1) 메인 실행기
- US100, XAUUSD 동시 감시 + 롤오버/지표 블랙아웃 + 4패널 AI 직접 주문 + 텔레그램 알림 + SQLite 기록
"""
import argparse
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, date
from pathlib import Path
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
from dotenv import load_dotenv

from chart_analyzer import analyze_comprehensive, enrich_timeframe, resolve_effective_windows, is_blackout_time
from chart_renderer import render_mtf_chart
from ai_agent import ComprehensiveAIAgent
from mt5_broker import HantecMT5Broker
from notifier import send_telegram

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("HANTEC_G1")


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
    conn.commit()
    return conn


def _make_demo_mtf():
    rng = np.random.default_rng(101)
    idx_m5 = pd.date_range("2026-11-15 00:00", periods=700, freq="5min", tz="UTC")
    rets = rng.normal(0.0001, 0.0015, size=700)
    rets[640:675] += 0.0026
    close = 26290.0 * np.exp(np.cumsum(rets))
    op = np.roll(close, 1); op[0] = close[0]
    sp = np.abs(rng.normal(0.0007, 0.0004, size=700)) * close
    df_m5 = pd.DataFrame({"Open": op, "High": np.maximum(op, close) + sp * 0.22, "Low": np.minimum(op, close) - sp * 0.22, "Close": close, "Volume": rng.integers(1000, 6000, size=700)}, index=idx_m5)
    idx_h1 = pd.date_range("2026-11-01 00:00", periods=100, freq="1h", tz="UTC")
    c_h1 = 26100.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.003, size=100)))
    o_h1 = np.roll(c_h1, 1); o_h1[0] = c_h1[0]
    df_h1 = pd.DataFrame({"Open": o_h1, "High": np.maximum(o_h1, c_h1) * 1.001, "Low": np.minimum(o_h1, c_h1) * 0.999, "Close": c_h1, "Volume": 50000}, index=idx_h1)
    idx_d1 = pd.date_range("2026-10-15 00:00", periods=30, freq="1D", tz="UTC")
    c_d1 = 25900.0 * np.exp(np.cumsum(rng.normal(0.001, 0.006, size=30)))
    o_d1 = np.roll(c_d1, 1); o_d1[0] = c_d1[0]
    df_d1 = pd.DataFrame({"Open": o_d1, "High": np.maximum(o_d1, c_d1) * 1.003, "Low": np.minimum(o_d1, c_d1) * 0.997, "Close": c_d1, "Volume": 500000}, index=idx_d1)
    return df_m5, df_h1, df_d1


def run_cycle(sym: str, df_m5, df_h1, df_d1, idx_m5: int, scfg: dict, agent: ComprehensiveAIAgent, broker: HantecMT5Broker, db):
    rep = analyze_comprehensive(sym, df_m5, df_h1, df_d1, scfg, idx_m5)
    if rep.direction == "WAIT":
        return False

    wins = rep.effective_windows
    png_path = Path("charts") / f"G1_{sym}_{rep.active_zoom_mode}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
    render_mtf_chart(enrich_timeframe(df_m5, scfg["chartAnalysis"], wins), enrich_timeframe(df_h1, scfg["chartAnalysis"], wins), enrich_timeframe(df_d1, scfg["chartAnalysis"], wins), idx_m5, rep, png_path)

    dec = agent.decide(rep, png_path)
    log.info(f"[G1 | {sym} | {rep.active_zoom_mode.upper()}] 점수={rep.score} ({rep.direction}) | AI={dec.decision} ({dec.confidence}%) | {dec.reason}")

    order_resp = []
    if dec.decision in ("EXECUTE_BUY", "EXECUTE_SELL"):
        risk_pct = scfg["moneyManagement"]["maxRiskPctPerTrade"] * dec.risk_scale
        order_resp = broker.open_split_order(sym, rep.direction, rep.stop_loss, rep.tp1, rep.tp2, rep.magic, risk_pct)
        log.info(f">>> [G1 | {sym}] 2분할 주문 결과: {order_resp}")
        send_telegram(f"{sym} {rep.direction} 2분할 체결 시도\n점수: {rep.score} | AI신뢰도: {dec.confidence}%\n진입: {rep.entry_price:.2f} | SL: {rep.stop_loss:.2f} | TP1: {rep.tp1:.2f}\n근거: {dec.reason}")

    db.execute(
        "INSERT INTO g1_journal (ts, version, symbol, zoom_mode, direction, chart_score, summary, ai_decision, ai_confidence, ai_reason, chart_png, order_resp) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (datetime.now().isoformat(), "G1", sym, rep.active_zoom_mode, rep.direction, rep.score, rep.summary_text, dec.decision, dec.confidence, dec.reason, str(png_path), str(order_resp)),
    )
    db.commit()
    return True


def main():
    p = argparse.ArgumentParser(description="한텍 선물 자동매매 (G1)")
    p.add_argument("--demo-run", action="store_true", help="한텍 G1 전체 파이프라인(하한/롤오버/4패널/AI) 검증")
    args = p.parse_args()

    scfg = json.loads(Path("strategies_config.json").read_text(encoding="utf-8"))
    db = init_db()
    agent = ComprehensiveAIAgent(scfg)
    broker = HantecMT5Broker(scfg)

    if args.demo_run:
        # 1) 롤오버 블랙아웃 검증
        blocked, msg = is_blackout_time(scfg, datetime(2026, 12, 17, 6, 15, tzinfo=ZoneInfo("Asia/Seoul")))
        assert blocked, "롤오버 차단 실패"
        print(f"[G1 롤오버 차단 검증 통과] {msg}")
        # 2) 최소 하한 강제 검증
        tcfg = json.loads(json.dumps(scfg))
        tcfg["windowControls"]["targetBars"]["macroTrendlineBars"] = 3
        eff = resolve_effective_windows(tcfg)
        assert eff["macroTrendlineBars"] == 60
        print(f"[G1 최소 하한 검증 통과] macroTrendlineBars=3 -> {eff['macroTrendlineBars']}봉 강제 보정")
        # 3) US100 4패널 종합 분석 + AI 심사
        df_m5, df_h1, df_d1 = _make_demo_mtf()
        hits = 0
        for i in range(260, len(df_m5)):
            if run_cycle("US100", df_m5, df_h1, df_d1, i, scfg, agent, broker, db):
                hits += 1
                if hits >= 2:
                    break
        print(f"[G1 DEMO-RUN 완료] US100 4패널 AI 주문 파이프라인 {hits}건 정상 검증됨")
        db.close()
        return

    broker.connect()
    symbols = [s.strip() for s in os.getenv("SYMBOLS", "US100,XAUUSD").split(",") if s.strip()]
    last_ts = {s: None for s in symbols}
    day_bal = broker.get_balance()
    cur_day = date.today()
    locked = False
    log.info(f"한텍 선물 자동매매 (G1) 시작 | 모드={broker.mode} | 종목={symbols}")
    send_telegram(f"한텍 선물 자동매매 G1 가동 시작 (모드: {broker.mode}, 종목: {', '.join(symbols)})")

    try:
        while True:
            if date.today() != cur_day:
                cur_day = date.today()
                day_bal = broker.get_balance()
                locked = False

            dd = ((day_bal - broker.get_balance()) / max(day_bal, 1.0)) * 100.0
            if not locked and dd >= scfg["globalGuards"]["dailyMaxLossPct"]:
                locked = True
                log.warning("일일 최대 손실 도달 -> 당일 신규 진입 잠금!")
                send_telegram(f"⚠️ 일일 최대 손실({scfg['globalGuards']['dailyMaxLossPct']}%) 도달 — 당일 신규 주문 잠금")

            blackout, b_msg = is_blackout_time(scfg)
            for sym in symbols:
                if scfg["moneyManagement"]["moveLegBToBreakEvenOnTp1"]:
                    for mv in broker.check_and_move_breakeven(sym, scfg["moneyManagement"]["breakEvenBufferPoints"]):
                        log.info(mv); send_telegram(mv)
                if locked or blackout:
                    continue
                df_m5, df_h1, df_d1 = broker.fetch_mtf_rates(sym)
                if df_m5.empty or df_h1.empty or df_d1.empty:
                    continue
                closed_idx = len(df_m5) - 2
                ts = df_m5.index[closed_idx]
                if ts == last_ts[sym]:
                    continue
                last_ts[sym] = ts
                run_cycle(sym, df_m5, df_h1, df_d1, closed_idx, scfg, agent, broker, db)
            time.sleep(5)
    except KeyboardInterrupt:
        log.info("한텍 선물 자동매매 (G1) 안전 종료")
    finally:
        broker.disconnect()
        db.close()


if __name__ == "__main__":
    main()
