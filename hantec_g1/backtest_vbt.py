"""
한텍 선물 자동매매 (G1) — vectorbt 백테스트

신호는 실매매와 같은 chart_analyzer.analyze_comprehensive로 만들고, 체결은 G1 규칙대로 시뮬레이션한 뒤
vectorbt Portfolio.from_orders로 손익·낙폭·거래 통계를 계산합니다. (두 계산의 최종 손익을 서로 대조)

G1 규칙 반영
- 신호: 확정 5분봉 종가 기준 → 다음 봉 시가에 진입 (매수 = 시가+스프레드, 매도 = 시가)
- 2분할: Leg A(TP1) / Leg B(TP2) 50:50, 합산 위험 = 평가금액 × maxRiskPctPerTrade
- 손절: 신호봉 저·고점 ∓ slBufferTicks×point, TP는 실제 진입가 기준 RR로 재계산
- Leg A 익절 시 다음 봉부터 Leg B 손절 = 진입가 ± breakEvenBufferPoints×point
- 종목당 1세트, 롤오버·경제지표 블랙아웃, 스프레드 상한, 평가금액 기준 일일 손실 잠금(뉴욕 17시 교체)
- 같은 봉에서 손절·익절이 모두 닿으면 손절로 처리(보수적)

실매매와 다른 점 (결과 해석 시 주의)
- AI 심사: 기본은 미적용(--ai none). --ai mock은 ai_agent의 MOCK 규칙(점수 70+, 진행 꼬리 25% 이하)을 적용
- 랏 반올림·최소 랏·trade_stops_level은 반영하지 않음 (연속 수량)
- 매수 청산은 Bid(차트 가격), 매도 청산은 Ask(차트 가격 + 봉 스프레드)로 계산
- 1 가격 단위 × 수량 1 = 계좌 통화 1 로 손익을 계산 (MT5 tick_value 미반영 — 비율 지표 위주로 해석)

사용 예
  python backtest_vbt.py --synthetic                                   # 오프라인 동작 확인
  python backtest_vbt.py --symbol US100 --data-dir data                # MT5에서 내보낸 CSV로 실행
  python backtest_vbt.py --symbol XAUUSD --split 2026-07-01 --sweep    # 상반기 선정 → 하반기 검증
  python backtest_vbt.py --symbol US100 --split 2026-07-01 --compare   # 밴드 돌파형/반전형·시간봉 비중 변형 비교
"""
import copy
import argparse
import itertools
import json
import time
import warnings
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from chart_analyzer import analyze_comprehensive, decide_direction, is_blackout_time, preenrich, validate_event_blackouts

warnings.filterwarnings("ignore", category=UserWarning, module="vectorbt")
NY, KST = ZoneInfo("America/New_York"), ZoneInfo("Asia/Seoul")
M5 = pd.Timedelta(minutes=5)


# ---------------------------------------------------------------- 데이터
def load_csv(data_dir: Path, symbol: str):
    out = []
    for tf in ("M5", "H1", "D1"):
        f = data_dir / f"{symbol}_{tf}.csv"
        if not f.exists():
            raise SystemExit(f"{f} 없음 — 먼저 export_mt5_history.py로 내보내세요.")
        df = pd.read_csv(f, parse_dates=["Datetime"]).set_index("Datetime").sort_index()
        df.index = pd.to_datetime(df.index, utc=True)
        out.append(df[~df.index.duplicated(keep="last")])
    m5, h1, d1 = out
    if "Spread" not in m5 or "Point" not in m5:
        raise SystemExit("M5 CSV에 Spread·Point 열이 필요합니다 (export_mt5_history.py 형식).")
    return m5, h1, d1


def synthetic(spread_points: int = 40, point: float = 0.01):
    from live_ai_trader import _make_demo_mtf
    m5, h1, d1 = _make_demo_mtf(days=60)
    m5["Spread"], m5["Point"] = spread_points, point
    return m5, h1, d1


# ---------------------------------------------------------------- 신호
def compute_signals(symbol, m5, h1, d1, scfg, log_every=5000):
    """모든 확정 5분봉에 대해 롱·숏 종합 점수와 손절 기준을 계산 (파라미터 스윕에서 재사용)"""
    pre = preenrich(m5, h1, scfg)
    e = pre["m5"]
    n = len(m5)
    l_sc = np.full(n, np.nan); s_sc = np.full(n, np.nan)
    t0 = time.time()
    for i in range(1, n):
        rep = analyze_comprehensive(symbol, m5, h1, d1, scfg, i, pre=pre)
        sc = rep.details.get("scores") if rep.details else None
        if sc:
            l_sc[i], s_sc[i] = sc["long_score"], sc["short_score"]
        if log_every and i % log_every == 0:
            print(f"  신호 계산 {i:,}/{n:,}봉 ({time.time() - t0:.0f}초)")
    mm = scfg["moneyManagement"]
    if mm["usePrevCandleStop"]:
        sl_long, sl_short = e["Low"].to_numpy(), e["High"].to_numpy()
    else:
        sl_long = e["Low"].rolling(11, min_periods=1).min().to_numpy()
        sl_short = e["High"].rolling(11, min_periods=1).max().to_numpy()
    return pd.DataFrame({"long_score": l_sc, "short_score": s_sc, "sl_long": sl_long, "sl_short": sl_short,
                         "up_wick": e["upper_wick_ratio"].to_numpy(), "dn_wick": e["lower_wick_ratio"].to_numpy()},
                        index=m5.index)


# ---------------------------------------------------------------- 시뮬레이션
@dataclass
class Params:
    min_score: int
    tp1_rr: float
    tp2_rr: float
    risk_pct: float
    ai: str = "none"

    def label(self):
        return f"score{self.min_score}_rr{self.tp1_rr}-{self.tp2_rr}_risk{self.risk_pct}_ai-{self.ai}"


@dataclass
class Leg:
    set_id: int
    leg: str
    side: str
    size: float
    entry_i: int
    entry: float
    sl: float
    tp: float
    risk: float
    be_from: int | None = None
    exit_i: int | None = None
    exit: float | None = None
    reason: str = ""
    extra: dict = field(default_factory=dict)


def _mock_ai_ok(score, wick, min_conf):
    conf = min(95, score + 5)
    return score >= 70 and wick <= 0.25 and conf >= min_conf


def simulate(m5: pd.DataFrame, sig: pd.DataFrame, scfg: dict, symbol: str, p: Params, capital: float,
             start: pd.Timestamp | None = None, end: pd.Timestamp | None = None):
    g, mm = scfg["globalGuards"], scfg["moneyManagement"]
    spec = g["symbolSpecs"].get(symbol, {})
    max_sp = spec.get("maxSpreadPoints", 120)
    reset_h = int(g.get("tradingDayResetHourNY", 17))
    min_conf = int(scfg["aiAgent"].get("minConfidence", 72))

    idx = m5.index
    lo_i = 0 if start is None else int(idx.searchsorted(start))
    hi_i = len(idx) if end is None else int(idx.searchsorted(end))
    O, H, L, C = (m5[c].to_numpy(float) for c in ("Open", "High", "Low", "Close"))
    point = m5["Point"].to_numpy(float)
    sp_pts = m5["Spread"].to_numpy(float)
    spr = sp_pts * point
    lsc, ssc = sig["long_score"].to_numpy(), sig["short_score"].to_numpy()
    sll, sls = sig["sl_long"].to_numpy(), sig["sl_short"].to_numpy()
    upw, dnw = sig["up_wick"].to_numpy(), sig["dn_wick"].to_numpy()
    bar_close = idx + M5
    day_key = ((bar_close.tz_convert(NY) - pd.Timedelta(hours=reset_h)).date)
    kst_close = bar_close.tz_convert(KST)
    sl_buf_ticks = int(spec.get("slBufferTicks", 0))
    be_pts = int(mm.get("breakEvenBufferPoints", 5))

    realized = 0.0
    open_legs: list[Leg] = []
    closed: list[Leg] = []
    pending = None
    equity = np.full(len(idx), np.nan)
    cur_day, day_start_eq, locked = None, capital, False
    skips = {"blackout": 0, "spread": 0, "locked": 0, "ai": 0, "sl_side": 0, "busy": 0}
    set_id = 0

    def mtm(i):
        u = 0.0
        for lg in open_legs:
            u += (C[i] - lg.entry) * lg.size if lg.side == "BUY" else (lg.entry - (C[i] + spr[i])) * lg.size
        return capital + realized + u

    for i in range(lo_i, hi_i):
        # 1) 직전 봉 신호의 진입 (현재 봉 시가)
        if pending is not None:
            side, sl_ref = pending
            pending = None
            if sp_pts[i] > max_sp:
                skips["spread"] += 1
            else:
                sgn = 1 if side == "BUY" else -1
                entry = O[i] + spr[i] if side == "BUY" else O[i]
                sl = sl_ref - sgn * sl_buf_ticks * point[i]
                if (entry - sl) * sgn <= 0:
                    skips["sl_side"] += 1
                else:
                    risk = abs(entry - sl)
                    eq_now = capital + realized + sum(
                        ((O[i] - lg.entry) if lg.side == "BUY" else (lg.entry - O[i] - spr[i])) * lg.size for lg in open_legs)
                    size = eq_now * p.risk_pct / 100.0 / risk / 2.0
                    set_id += 1
                    for leg, rr in (("A", p.tp1_rr), ("B", p.tp2_rr)):
                        open_legs.append(Leg(set_id, leg, side, size, i, entry, sl, entry + sgn * risk * rr, risk))

        # 2) 손절·익절 (같은 봉 동시 도달 시 손절 우선)
        for lg in list(open_legs):
            sl_eff = lg.sl
            if lg.be_from is not None and i >= lg.be_from:
                sl_eff = lg.extra["be_sl"]
            if lg.side == "BUY":
                hit_sl, hit_tp = L[i] <= sl_eff, H[i] >= lg.tp
            else:
                hit_sl, hit_tp = H[i] + spr[i] >= sl_eff, L[i] + spr[i] <= lg.tp
            if hit_sl or hit_tp:
                px = sl_eff if hit_sl else lg.tp
                # 시가가 이미 손절가를 넘어선 갭은 시가 체결
                if hit_sl:
                    if lg.side == "BUY" and O[i] < sl_eff and i > lg.entry_i:
                        px = O[i]
                    if lg.side == "SELL" and O[i] + spr[i] > sl_eff and i > lg.entry_i:
                        px = O[i] + spr[i]
                lg.exit_i, lg.exit = i, px
                lg.reason = ("BE" if (lg.be_from is not None and i >= lg.be_from and abs(sl_eff - lg.entry) < lg.risk) else "SL") if hit_sl else "TP"
                realized += ((px - lg.entry) if lg.side == "BUY" else (lg.entry - px)) * lg.size
                open_legs.remove(lg); closed.append(lg)
                if lg.leg == "A" and lg.reason == "TP" and mm.get("moveLegBToBreakEvenOnTp1", True):
                    for b in open_legs:
                        if b.set_id == lg.set_id and b.leg == "B":
                            sgn = 1 if b.side == "BUY" else -1
                            be = b.entry + sgn * be_pts * point[i]
                            if (be - b.sl) * sgn > 0:
                                b.be_from, b.extra["be_sl"] = i + 1, be

        # 3) 평가금액·일일 손실 잠금
        equity[i] = mtm(i)
        if day_key[i] != cur_day:
            cur_day, locked = day_key[i], False
            day_start_eq = equity[i - 1] if i > lo_i and not np.isnan(equity[i - 1]) else capital
        if not locked and (day_start_eq - equity[i]) / day_start_eq * 100.0 >= g["dailyMaxLossPct"]:
            locked = True

        # 4) 현재 봉(확정) 신호 → 다음 봉 진입 예약
        if i + 1 >= hi_i or np.isnan(lsc[i]):
            continue
        side = decide_direction(int(lsc[i]), int(ssc[i]), g, p.min_score)
        if side == "WAIT":
            continue
        if open_legs:
            skips["busy"] += 1; continue
        if locked:
            skips["locked"] += 1; continue
        if is_blackout_time(scfg, kst_close[i].to_pydatetime())[0]:
            skips["blackout"] += 1; continue
        if p.ai == "mock":
            score = int(lsc[i] if side == "BUY" else ssc[i])
            if not _mock_ai_ok(score, upw[i] if side == "BUY" else dnw[i], min_conf):
                skips["ai"] += 1; continue
        pending = (side, sll[i] if side == "BUY" else sls[i])

    # 기간 끝: 남은 포지션 종가 청산
    last = hi_i - 1
    for lg in list(open_legs):
        px = C[last] if lg.side == "BUY" else C[last] + spr[last]
        lg.exit_i, lg.exit, lg.reason = last, px, "END"
        realized += ((px - lg.entry) if lg.side == "BUY" else (lg.entry - px)) * lg.size
        closed.append(lg)
    open_legs.clear()
    if hi_i > lo_i:
        equity[last] = capital + realized
    eq = pd.Series(equity[lo_i:hi_i], index=idx[lo_i:hi_i]).ffill().fillna(capital)
    return closed, eq, skips


# ---------------------------------------------------------------- vectorbt 집계
def vbt_report(m5: pd.DataFrame, legs: list[Leg], eq: pd.Series, capital: float) -> dict:
    import vectorbt as vbt
    idx = eq.index
    pos = {t: k for k, t in enumerate(idx)}
    size = np.zeros(len(idx)); notional = np.zeros(len(idx))
    for lg in legs:
        sgn = 1 if lg.side == "BUY" else -1
        for bar, qty, px in ((lg.entry_i, sgn * lg.size, lg.entry), (lg.exit_i, -sgn * lg.size, lg.exit)):
            k = pos[m5.index[bar]]
            size[k] += qty; notional[k] += qty * px
    has = size != 0
    price = np.where(has, notional / np.where(has, size, 1), np.nan)
    # 같은 봉에서 매수·매도가 상쇄되는 경우(수량 0, 손익 발생)는 직전 봉 체결로 분리할 수 없어 가격으로 보정
    zero_pnl = (~has) & (notional != 0)
    big = 1e12  # CFD 증거금 거래 → 현금 제약 없이 손익만 집계
    close = m5["Close"].reindex(idx)
    pf = vbt.Portfolio.from_orders(close, pd.Series(np.where(has, size, np.nan), index=idx),
                                   price=pd.Series(price, index=idx), size_type="amount", direction="both",
                                   init_cash=big, freq="5min")
    vbt_pnl = float(pf.value().iloc[-1] - big) - float(notional[zero_pnl].sum())
    sim_pnl = float(eq.iloc[-1] - capital)

    rets = eq.pct_change().fillna(0.0)
    rs = rets.vbt.returns(freq="5min", year_freq="365 days")
    sets = {}
    for lg in legs:
        s = sets.setdefault(lg.set_id, {"side": lg.side, "pnl": 0.0, "risk_money": 0.0})
        s["pnl"] += ((lg.exit - lg.entry) if lg.side == "BUY" else (lg.entry - lg.exit)) * lg.size
        s["risk_money"] += lg.risk * lg.size
    sdf = pd.DataFrame(sets.values())

    def side_stats(df):
        if df.empty:
            return {"sets": 0}
        wins, losses = df[df.pnl > 0].pnl.sum(), -df[df.pnl < 0].pnl.sum()
        return {"sets": int(len(df)), "win_rate_pct": round(float((df.pnl > 0).mean() * 100), 1),
                "net_pnl": round(float(df.pnl.sum()), 2),
                "profit_factor": round(float(wins / losses), 2) if losses > 0 else None,
                "avg_R": round(float((df.pnl / df.risk_money).mean()), 3)}

    leg_reasons = pd.Series([f"{lg.leg}:{lg.reason}" for lg in legs]).value_counts().to_dict() if legs else {}
    return {
        "capital": capital, "final_equity": round(float(eq.iloc[-1]), 2), "net_pnl": round(sim_pnl, 2),
        "total_return_pct": round(sim_pnl / capital * 100, 2),
        "max_drawdown_pct": round(float(rs.max_drawdown()) * 100, 2) if len(eq) > 1 else 0.0,
        "sharpe": round(float(rs.sharpe_ratio()), 2) if rets.std() > 0 else None,
        "all": side_stats(sdf), "long": side_stats(sdf[sdf.side == "BUY"] if not sdf.empty else sdf),
        "short": side_stats(sdf[sdf.side == "SELL"] if not sdf.empty else sdf),
        "leg_exits": leg_reasons,
        "vectorbt_check": {"vbt_pnl": round(vbt_pnl, 2), "sim_pnl": round(sim_pnl, 2),
                           "match": bool(abs(vbt_pnl - sim_pnl) <= max(1e-6, abs(sim_pnl) * 1e-6) + 1e-6)},
        "_pf": pf,
    }


def legs_frame(m5, legs):
    return pd.DataFrame([{
        "set": lg.set_id, "leg": lg.leg, "side": lg.side, "entry_time": m5.index[lg.entry_i], "entry": lg.entry,
        "sl": lg.sl, "tp": lg.tp, "size": lg.size, "exit_time": m5.index[lg.exit_i], "exit": lg.exit, "reason": lg.reason,
        "pnl": ((lg.exit - lg.entry) if lg.side == "BUY" else (lg.entry - lg.exit)) * lg.size,
    } for lg in legs])


def save_equity_png(eq: pd.Series, path: Path, title: str):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(2, 1, figsize=(11, 6), dpi=110, sharex=True, gridspec_kw={"height_ratios": [3, 1]})
    ax[0].plot(eq.index, eq.values, color="#2563eb", linewidth=1.1); ax[0].set_title(title); ax[0].grid(alpha=0.3)
    dd = eq / eq.cummax() - 1
    ax[1].fill_between(dd.index, dd.values * 100, 0, color="#dc2626", alpha=0.4); ax[1].set_ylabel("DD %"); ax[1].grid(alpha=0.3)
    fig.tight_layout(); fig.savefig(path); plt.close(fig)


def clean(rep):
    return {k: v for k, v in rep.items() if not k.startswith("_")}


# ---------------------------------------------------------------- 변형 비교
def compare_variants(symbol: str, scfg: dict) -> list[tuple[str, dict]]:
    """강의 2강 검토에서 나온 두 가지 미확정 해석을 설정 변형으로 만든다 (기본값 = 현재 실매매 설정)"""
    spec = scfg["globalGuards"]["symbolSpecs"].get(symbol, {})
    base_w = {"D1": 12, "H1": 13, **spec.get("tfWeights", {})}
    weights = [("tf-D1H1", base_w)]
    if symbol == "US100":  # 2:00:24 "나스닥은 60분봉만" — 일봉 점수를 H1로 이전(총 25점 유지)
        weights.append(("tf-H1only", {"D1": 0, "H1": base_w["D1"] + base_w["H1"]}))
    out = []
    for mode in ("breakout", "reversal", "both"):
        for wname, w in weights:
            c = copy.deepcopy(scfg)
            c["chartAnalysis"]["bandSignalMode"] = mode
            c["globalGuards"]["symbolSpecs"].setdefault(symbol, {})["tfWeights"] = dict(w)
            out.append((f"band-{mode}_{wname}", c))
    return out


def run_compare(a, scfg, m5, h1, d1):
    mm, g = scfg["moneyManagement"], scfg["globalGuards"]
    p = Params(int(g["minComprehensiveScore"]), mm["tp1RR"], mm["tp2RR"], mm["maxRiskPctPerTrade"], a.ai)
    split = pd.Timestamp(a.split, tz="UTC") if a.split else None
    run_dir = Path(a.out) / f"{a.symbol}_compare_{pd.Timestamp.now().strftime('%Y%m%d_%H%M%S')}"
    run_dir.mkdir(parents=True, exist_ok=True)
    rows, detail = [], {}
    cur_mode = scfg["chartAnalysis"].get("bandSignalMode", "breakout")
    for name, c in compare_variants(a.symbol, scfg):
        t0 = time.time()
        sig = compute_signals(a.symbol, m5, h1, d1, c, log_every=0)
        periods = [("in_sample", None, split), ("out_of_sample", split, None)] if split else [("full", None, None)]
        detail[name] = {}
        for tag, st, en in periods:
            legs, eq, skips = simulate(m5, sig, c, a.symbol, p, a.capital, st, en)
            r = vbt_report(m5, legs, eq, a.capital)
            detail[name][tag] = clean(r) | {"skips": skips}
            rows.append({"variant": name, "period": tag, "net_pnl": r["net_pnl"], "return_pct": r["total_return_pct"],
                         "max_dd_pct": r["max_drawdown_pct"], "sets": r["all"]["sets"],
                         "win_rate_pct": r["all"].get("win_rate_pct"), "pf": r["all"].get("profit_factor"),
                         "avg_R": r["all"].get("avg_R"), "long_pnl": r["long"].get("net_pnl"),
                         "short_pnl": r["short"].get("net_pnl"), "vbt_match": r["vectorbt_check"]["match"]})
        print(f"  {name}: {time.time() - t0:.0f}초")
    df = pd.DataFrame(rows)
    df.to_csv(run_dir / "compare.csv", index=False, encoding="utf-8-sig")
    sel_tag = "in_sample" if split else "full"
    sel = df[df.period == sel_tag].sort_values(["net_pnl", "max_dd_pct"], ascending=[False, False])
    best = sel.iloc[0].variant
    verdict = None
    if split:
        oos = df[(df.variant == best) & (df.period == "out_of_sample")].iloc[0]
        verdict = "채택 보류(검증 구간 거래 없음)" if oos.sets == 0 else ("채택 보류(검증 구간 손실)" if oos.net_pnl <= 0 else "검증 구간 통과")
    summary = {"symbol": a.symbol, "params": p.label(), "current_live_band_mode": cur_mode,
               "selected_on": sel_tag, "selected_variant": best, "verdict": verdict, "variants": detail}
    (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    with pd.option_context("display.width", 200, "display.max_columns", 20):
        print(df.drop(columns=["vbt_match"]).to_string(index=False))
    print(f"[선정({sel_tag} 순손익 1위)] {best}" + (f" → {verdict}" if verdict else ""))
    print(f"[vectorbt 대조] {'전부 일치' if df.vbt_match.all() else '불일치 있음'}")
    print(f"[저장] {run_dir}  ※ 실매매 설정은 자동 변경하지 않습니다.")


# ---------------------------------------------------------------- 실행
def main():
    ap = argparse.ArgumentParser(description="한텍 G1 vectorbt 백테스트")
    ap.add_argument("--symbol", default="US100")
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--synthetic", action="store_true", help="합성 데이터로 동작 확인")
    ap.add_argument("--start"); ap.add_argument("--end")
    ap.add_argument("--split", help="YYYY-MM-DD: 이전=선정 구간, 이후=검증 구간 (각각 별도 계좌)")
    ap.add_argument("--sweep", action="store_true", help="점수·RR 조합 스윕 (--split과 함께 쓰면 선정→검증)")
    ap.add_argument("--compare", action="store_true",
                    help="밴드 돌파형·반전형·둘 다 × 시간봉 비중(US100은 H1 전용 추가) 변형을 같은 기간·같은 파라미터로 비교")
    ap.add_argument("--ai", choices=["none", "mock"], default="none")
    ap.add_argument("--capital", type=float, default=10000.0)
    ap.add_argument("--out", default="reports")
    a = ap.parse_args()

    scfg = json.loads(Path("strategies_config.json").read_text(encoding="utf-8"))
    validate_event_blackouts(scfg)
    mm, g = scfg["moneyManagement"], scfg["globalGuards"]
    m5, h1, d1 = synthetic() if a.synthetic else load_csv(Path(a.data_dir), a.symbol)
    if a.start:
        m5 = m5[m5.index >= pd.Timestamp(a.start, tz="UTC")]
    if a.end:
        m5 = m5[m5.index < pd.Timestamp(a.end, tz="UTC")]
    print(f"[G1 백테스트] {a.symbol} M5 {len(m5):,}봉 ({m5.index[0]} ~ {m5.index[-1]}) | AI={a.ai}")

    if a.compare:
        run_compare(a, scfg, m5, h1, d1)
        return

    t0 = time.time()
    sig = compute_signals(a.symbol, m5, h1, d1, scfg)
    print(f"[신호 계산 완료] {time.time() - t0:.0f}초")

    run_dir = Path(a.out) / f"{a.symbol}_{pd.Timestamp.now().strftime('%Y%m%d_%H%M%S')}"
    run_dir.mkdir(parents=True, exist_ok=True)
    base = Params(int(g["minComprehensiveScore"]), mm["tp1RR"], mm["tp2RR"], mm["maxRiskPctPerTrade"], a.ai)
    split = pd.Timestamp(a.split, tz="UTC") if a.split else None

    def run(p, start=None, end=None, tag=""):
        legs, eq, skips = simulate(m5, sig, scfg, a.symbol, p, a.capital, start, end)
        rep = vbt_report(m5, legs, eq, a.capital)
        rep.update({"params": p.label(), "period": f"{eq.index[0]} ~ {eq.index[-1]}", "skips": skips})
        return rep, legs, eq

    summary = {"symbol": a.symbol, "ai": a.ai, "synthetic": a.synthetic}
    if a.sweep:
        grid = [Params(s, r1, r2, base.risk_pct, a.ai)
                for s, r1, r2 in itertools.product((60, 65, 70, 75), (1.0, 1.5, 2.0), (2.5, 3.5, 5.0)) if r2 > r1]
        rows = []
        for p in grid:
            r, _, _ = run(p, None, split)
            rows.append({"params": p.label(), "min_score": p.min_score, "tp1_rr": p.tp1_rr, "tp2_rr": p.tp2_rr,
                         "net_pnl": r["net_pnl"], "max_dd_pct": r["max_drawdown_pct"], "sets": r["all"]["sets"],
                         "win_rate_pct": r["all"].get("win_rate_pct"), "pf": r["all"].get("profit_factor")})
        sw = pd.DataFrame(rows).sort_values(["net_pnl", "max_dd_pct"], ascending=[False, False])
        sw.to_csv(run_dir / "sweep_in_sample.csv", index=False, encoding="utf-8-sig")
        best = sw.iloc[0]
        base = Params(int(best.min_score), float(best.tp1_rr), float(best.tp2_rr), base.risk_pct, a.ai)
        print(f"[스윕] {len(grid)}개 조합 → 선정: {base.label()} (선정 구간 순손익 {best.net_pnl:,.2f}, 낙폭 {best.max_dd_pct}%)")
        summary["sweep_top5"] = sw.head(5).to_dict("records")

    rep_is, legs_is, eq_is = run(base, None, split)
    summary["in_sample" if split else "full"] = clean(rep_is)
    legs_frame(m5, legs_is).to_csv(run_dir / ("trades_in_sample.csv" if split else "trades.csv"), index=False, encoding="utf-8-sig")
    save_equity_png(eq_is, run_dir / ("equity_in_sample.png" if split else "equity.png"), f"G1 {a.symbol} {base.label()}")
    if split:
        rep_oos, legs_oos, eq_oos = run(base, split, None)
        summary["out_of_sample"] = clean(rep_oos)
        verdict = "채택 보류(검증 구간 거래 없음)" if rep_oos["all"]["sets"] == 0 else (
            "채택 보류(검증 구간 손실)" if rep_oos["net_pnl"] <= 0 else "검증 구간 통과")
        summary["verdict"] = verdict
        legs_frame(m5, legs_oos).to_csv(run_dir / "trades_out_of_sample.csv", index=False, encoding="utf-8-sig")
        save_equity_png(eq_oos, run_dir / "equity_out_of_sample.png", f"G1 {a.symbol} OOS {base.label()}")

    (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    for k in ("full", "in_sample", "out_of_sample"):
        if k in summary:
            s = summary[k]
            print(f"[{k}] 순손익 {s['net_pnl']:,.2f} ({s['total_return_pct']}%) | 최대낙폭 {s['max_drawdown_pct']}% | "
                  f"세트 {s['all']['sets']} 승률 {s['all'].get('win_rate_pct')}% PF {s['all'].get('profit_factor')} | "
                  f"롱 {s['long'].get('net_pnl')} / 숏 {s['short'].get('net_pnl')} | vectorbt 대조 {'일치' if s['vectorbt_check']['match'] else '불일치'}")
    if "verdict" in summary:
        print(f"[판정] {summary['verdict']}")
    print(f"[저장] {run_dir}")


if __name__ == "__main__":
    main()
