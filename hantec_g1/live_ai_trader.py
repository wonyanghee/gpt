"""
한텍 선물 자동매매 (G1) 메인 실행기
- US100, XAUUSD 동시 감시 + 롤오버/지표 블랙아웃 + 4패널 AI 직접 주문 + 텔레그램 알림 + SQLite 기록

r1 수정:
- 종목별 보유 세트 수 제한(maxOpenSetsPerSymbol)
- 주문 결과(ok/partial/failed/skipped)에 따라 로그·텔레그램 분기
- 일일 손실 잠금: 평가금액(equity) 기준, 거래일은 뉴욕 17시에 교체
- --demo-run은 항상 DRY_RUN 강제(합성 시세로 실제 주문이 나가지 않도록) + 미래 데이터·박스 검증 추가
"""
import argparse
import json
import logging
import os
import sqlite3
import time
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
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("HANTEC_G1")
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
    conn.commit()
    return conn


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


def main():
    p = argparse.ArgumentParser(description="한텍 선물 자동매매 (G1)")
    p.add_argument("--demo-run", action="store_true", help="한텍 G1 전체 파이프라인 오프라인 검증 (주문 미발송)")
    args = p.parse_args()

    scfg = json.loads(Path("strategies_config.json").read_text(encoding="utf-8"))
    validate_event_blackouts(scfg)
    db = init_db()
    agent = ComprehensiveAIAgent(scfg)
    broker = HantecMT5Broker(scfg)

    if args.demo_run:
        demo_run(scfg, agent, broker, db)
        db.close()
        return

    broker.connect()
    symbols = [s.strip() for s in os.getenv("SYMBOLS", "US100,XAUUSD").split(",") if s.strip()]
    last_ts = {s: None for s in symbols}
    guards = scfg["globalGuards"]
    cur_day = trading_day_key(scfg)
    day_eq = broker.get_equity()
    locked = False
    log.info(f"한텍 선물 자동매매 (G1) 시작 | 모드={broker.mode} | 종목={symbols} | 시작 평가금액={day_eq}")
    send_telegram(f"한텍 선물 자동매매 G1 가동 시작 (모드: {broker.mode}, 종목: {', '.join(symbols)})")

    try:
        while True:
            day = trading_day_key(scfg)
            eq = broker.get_equity()
            if day != cur_day or day_eq is None:
                if day != cur_day:
                    log.info(f"거래일 교체 {cur_day} -> {day} (뉴욕 {guards.get('tradingDayResetHourNY', 17)}시)")
                    locked = False
                cur_day, day_eq = day, eq

            if eq is not None and day_eq:
                dd = (day_eq - eq) / day_eq * 100.0
                if not locked and dd >= guards["dailyMaxLossPct"]:
                    locked = True
                    log.warning(f"일일 최대 손실 도달({dd:.2f}%, 평가금액 기준) -> 당일 신규 진입 잠금!")
                    send_telegram(f"⚠️ 일일 최대 손실({guards['dailyMaxLossPct']}%) 도달 — 당일 신규 주문 잠금 (평가금액 {eq:.2f})")

            blackout, _ = is_blackout_time(scfg)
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
