"""
backtest_vbt 체결 규칙 검증 (손으로 만든 봉·신호)
실행: python tests/test_backtest_sim.py
"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import backtest_vbt as bt  # noqa: E402
from chart_analyzer import analyze_comprehensive, preenrich  # noqa: E402

CFG = json.loads((ROOT / "strategies_config.json").read_text(encoding="utf-8"))
CFG["globalGuards"]["symbolSpecs"]["T"] = {"maxSpreadPoints": 100, "slBufferTicks": 0}
CFG["globalGuards"]["rolloverBlackoutKST"]["enabled"] = False
CFG["moneyManagement"]["breakEvenBufferPoints"] = 0


def frame(bars, spread=0):
    # 뉴욕 장중(블랙아웃·거래일 경계와 무관한 시각)
    idx = pd.date_range("2026-12-01 15:00", periods=len(bars), freq="5min", tz="UTC")
    df = pd.DataFrame(bars, columns=["Open", "High", "Low", "Close"], index=idx)
    df["Spread"], df["Point"] = spread, 1.0
    return df


def signals(df, at: dict):
    """at = {bar_index: ("BUY"|"SELL", sl_ref)}"""
    n = len(df)
    s = pd.DataFrame({"long_score": np.nan, "short_score": np.nan, "sl_long": np.nan, "sl_short": np.nan,
                      "up_wick": 0.0, "dn_wick": 0.0}, index=df.index)
    s.loc[:, ["long_score", "short_score"]] = 0
    for i, (side, sl) in at.items():
        s.iloc[i, s.columns.get_loc("long_score" if side == "BUY" else "short_score")] = 80
        s.iloc[i, s.columns.get_loc("sl_long" if side == "BUY" else "sl_short")] = sl
    return s


P = bt.Params(65, 1.0, 2.0, 1.0)


def run(df, sig, cap=10000.0):
    legs, eq, skips = bt.simulate(df, sig, CFG, "T", P, cap)
    return {f"{l.leg}": l for l in legs}, eq, skips


def test_tp1_then_be():
    # 신호 0 → 1번 봉 시가 100 진입, SL 90(위험 10) → TP1 110, TP2 120. 2번 봉 TP1, 3번 봉 진입가 복귀 → B 본절
    df = frame([(100, 100, 100, 100), (100, 105, 99, 104), (104, 111, 103, 109), (109, 109, 99, 100), (100, 100, 100, 100)])
    legs, eq, _ = run(df, signals(df, {0: ("BUY", 90)}))
    assert legs["A"].reason == "TP" and legs["A"].exit == 110
    assert legs["B"].reason == "BE" and legs["B"].exit == 100
    size = 10000 * 0.01 / 10 / 2
    assert abs(eq.iloc[-1] - (10000 + size * 10)) < 1e-6


def test_sl_first_same_bar():
    df = frame([(100, 100, 100, 100), (100, 125, 89, 100), (100, 100, 100, 100)])
    legs, eq, _ = run(df, signals(df, {0: ("BUY", 90)}))
    assert legs["A"].reason == "SL" and legs["B"].reason == "SL"
    assert abs(eq.iloc[-1] - 9900) < 1e-6  # 합산 1% 손실


def test_short_uses_ask_and_spread_cap():
    # 매도 진입은 Bid(시가 100), 청산은 Ask = 가격 + 스프레드 2
    df = frame([(100, 100, 100, 100), (100, 100, 95, 96), (96, 96, 87, 88), (88, 88, 70, 71)], spread=2)
    legs, _, _ = run(df, signals(df, {0: ("SELL", 110)}))
    assert legs["A"].entry == 100 and legs["A"].reason == "TP" and legs["A"].exit == 90
    df2 = frame([(100, 100, 100, 100), (100, 100, 100, 100), (100, 100, 100, 100)], spread=500)
    legs2, _, skips = run(df2, signals(df2, {0: ("SELL", 110)}))
    assert not legs2 and skips["spread"] == 1


def test_one_set_and_daily_lock():
    df = frame([(100, 100, 100, 100)] * 2 + [(100, 100, 50, 50)] + [(50, 50, 50, 50)] * 3)
    sig = signals(df, {0: ("BUY", 99), 1: ("BUY", 99), 3: ("BUY", 40)})
    CFG["globalGuards"]["dailyMaxLossPct"] = 0.5
    try:
        legs, _, skips = run(df, sig)
    finally:
        CFG["globalGuards"]["dailyMaxLossPct"] = 3.0
    assert skips["busy"] == 1          # 1번 봉 신호: 이미 보유 중
    assert skips["locked"] == 1        # 3번 봉 신호: 1% 손실로 0.5% 잠금
    assert len(legs) == 2


def test_preenrich_matches_live_path():
    from live_ai_trader import _make_demo_mtf
    m5, h1, d1 = _make_demo_mtf(days=30)
    pre = preenrich(m5, h1, CFG)
    for i in (25 * 288, 25 * 288 + 333, 29 * 288 + 7):
        a = analyze_comprehensive("US100", m5.iloc[: i + 1], h1, d1, CFG, i)
        b = analyze_comprehensive("US100", m5, h1, d1, CFG, i, pre=pre)
        assert (a.direction, a.score, a.stop_loss, a.details["scores"]) == (b.direction, b.score, b.stop_loss, b.details["scores"])


def test_band_modes_and_tf_weights():
    import copy
    from live_ai_trader import _make_demo_mtf
    m5, h1, d1 = _make_demo_mtf(days=30)
    idxs = range(25 * 288, 25 * 288 + 1400)
    seen = {"breakout": 0, "reversal": 0}
    for mode in ("breakout", "reversal", "both"):
        c = copy.deepcopy(CFG); c["chartAnalysis"]["bandSignalMode"] = mode
        pre = preenrich(m5, h1, c)
        for i in idxs:
            r = analyze_comprehensive("US100", m5, h1, d1, c, i, pre=pre)
            b = r.details["bollinger"]
            if mode == "breakout":
                assert "두 하단 반전" not in r.summary_text and "두 상단 반전" not in r.summary_text
                seen["breakout"] += b["double_bb_up"] or b["double_bb_down"]
            if mode == "reversal":
                assert "더블비" not in r.summary_text
                seen["reversal"] += b["reversal_up"] or b["reversal_down"]
        # 사전 계산 경로 = 실매매 경로
        i = 25 * 288 + 777
        a1 = analyze_comprehensive("US100", m5.iloc[: i + 1], h1, d1, c, i)
        a2 = analyze_comprehensive("US100", m5, h1, d1, c, i, pre=pre)
        assert a1.details["scores"] == a2.details["scores"]
    assert seen["breakout"] > 0 and seen["reversal"] > 0, seen
    # H1 전용 비중: 일봉 점수 0
    c = copy.deepcopy(CFG); c["globalGuards"]["symbolSpecs"]["US100"]["tfWeights"] = {"D1": 0, "H1": 25}
    pre = preenrich(m5, h1, c)
    for i in idxs:
        r = analyze_comprehensive("US100", m5, h1, d1, c, i, pre=pre)
        assert "D1 " not in r.summary_text


def test_vectorbt_matches_sim():
    from live_ai_trader import _make_demo_mtf
    m5, h1, d1 = _make_demo_mtf(days=28)
    m5["Spread"], m5["Point"] = 40, 0.01
    m5 = m5.iloc[-1500:]
    rng = np.random.default_rng(7)
    at = {int(i): (("BUY", float(m5.Low.iloc[i]) - 5) if rng.random() < .5 else ("SELL", float(m5.High.iloc[i]) + 5))
          for i in rng.choice(np.arange(10, 1490), 60, replace=False)}
    legs, eq, _ = bt.simulate(m5, signals(m5, at), CFG, "T", P, 10000.0)
    rep = bt.vbt_report(m5, legs, eq, 10000.0)
    assert len(legs) > 10 and rep["vectorbt_check"]["match"], rep["vectorbt_check"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); print("PASS", name)
