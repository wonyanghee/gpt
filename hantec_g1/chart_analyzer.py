"""
한텍 선물 자동매매 (G1) — 5대 종합 차트 분석 + 유동 구간 제어 + 최소 봉 수 하한 강제 엔진

r1 수정:
- 박스·추세선은 현재(신호) 봉을 제외한 직전 봉으로만 계산 (돌파 판정 성립)
- H1·D1은 신호 5분봉 마감 시각 기준으로 확정된 봉만 사용 (미래 데이터 차단)
- S1: 5분 120이평 눌림 반등 (직전 종가 120선 위 + 현재 120선 재접촉 + 양봉 마감)
- 전봉 손절: 신호 완성봉의 저점(매수) / 고점(매도)
- 긴 꼬리 감점은 다른 캔들 조건과 무관하게 항상 적용
- 경제지표 블랙아웃 시각은 datetime으로 파싱 (형식 오류는 시작 시 차단)
"""
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd

KST = ZoneInfo("Asia/Seoul")
EVENT_FMT = "%Y-%m-%d %H:%M"
M5 = pd.Timedelta(minutes=5)
H1 = pd.Timedelta(hours=1)
D1 = pd.Timedelta(days=1)


@dataclass
class ComprehensiveReport:
    symbol: str
    direction: str          # "BUY" | "SELL" | "WAIT"
    score: int
    active_zoom_mode: str   # "macro" | "micro"
    entry_price: float
    stop_loss: float
    tp1: float
    tp2: float
    magic: int
    summary_text: str
    details: dict
    effective_windows: dict
    trendlines: dict
    boxes: dict


def validate_event_blackouts(scfg: dict) -> None:
    """customEventBlackoutsKST 형식 검증: [{"name": "CPI", "start": "YYYY-MM-DD HH:MM", "end": "YYYY-MM-DD HH:MM"}]"""
    for i, ev in enumerate(scfg["globalGuards"].get("customEventBlackoutsKST", [])):
        try:
            st = datetime.strptime(ev["start"], EVENT_FMT)
            en = datetime.strptime(ev["end"], EVENT_FMT)
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(f"customEventBlackoutsKST[{i}] 형식 오류 ({e}). 예: "
                             '{"name": "CPI", "start": "2026-12-10 22:00", "end": "2026-12-10 23:00"}')
        if en < st:
            raise ValueError(f"customEventBlackoutsKST[{i}] 종료가 시작보다 빠릅니다.")


def is_blackout_time(scfg: dict, now_kst: datetime | None = None) -> tuple[bool, str]:
    """롤오버 시간대(KST 05:55~07:10) 및 사용자 지정 경제지표 블랙아웃 여부 확인"""
    now = (now_kst or datetime.now(KST)).astimezone(KST)
    rb = scfg["globalGuards"].get("rolloverBlackoutKST", {})
    if rb.get("enabled", True):
        cur_m = now.hour * 60 + now.minute
        st_m = int(rb.get("startHour", 5)) * 60 + int(rb.get("startMin", 55))
        en_m = int(rb.get("endHour", 7)) * 60 + int(rb.get("endMin", 10))
        if st_m <= cur_m <= en_m:
            return True, f"롤오버 블랙아웃 시간대 ({now.strftime('%H:%M')} KST)"

    naive = now.replace(tzinfo=None)
    for ev in scfg["globalGuards"].get("customEventBlackoutsKST", []):
        if datetime.strptime(ev["start"], EVENT_FMT) <= naive <= datetime.strptime(ev["end"], EVENT_FMT):
            return True, f"경제지표 블랙아웃: {ev.get('name', 'Event')}"
    return False, ""


def resolve_effective_windows(scfg: dict) -> dict:
    wc = scfg["windowControls"]
    targets = wc["targetBars"]
    floors = wc["hardMinimumFloors"]
    resolved = {}
    for key, floor_val in floors.items():
        if key.startswith("minFetch"):
            resolved[key] = int(floor_val)
        else:
            resolved[key] = max(int(floor_val), int(targets.get(key, floor_val)))
    return resolved


def align_higher_timeframes(df_m5: pd.DataFrame, df_h1: pd.DataFrame, df_d1: pd.DataFrame, idx_m5: int):
    """신호 5분봉 마감 시각 기준으로 확정된 H1·D1과 당일(진행 중) D1 봉을 반환"""
    ts = df_m5.index[idx_m5]
    bar_close = ts + M5
    h1_closed = df_h1.iloc[: df_h1.index.searchsorted(bar_close - H1, side="right")]
    n_d1 = df_d1.index.searchsorted(bar_close - D1, side="right")
    d1_closed = df_d1.iloc[:n_d1]
    d1_cur = None
    if n_d1 < len(df_d1) and df_d1.index[n_d1] <= ts:
        d1_cur = df_d1.iloc[n_d1]
    return h1_closed, d1_closed, d1_cur


def enrich_timeframe(df: pd.DataFrame, cfg: dict, wins: dict) -> pd.DataFrame:
    out = df.copy()
    bb_lb = wins["bbLookbackBars"]
    c_lb = wins["candleCompareBars"]

    out["sma20"] = out["Close"].rolling(cfg["smaShort"]).mean()
    out["sma120"] = out["Close"].rolling(cfg["smaLong"]).mean()
    std1 = out["Close"].rolling(cfg["bb1Period"]).std(ddof=0)
    out["bb1_upper"] = out["sma20"] + cfg["bb1Std"] * std1
    out["bb1_lower"] = out["sma20"] - cfg["bb1Std"] * std1
    out["bb1_bw"] = (out["bb1_upper"] - out["bb1_lower"]) / out["sma20"].replace(0, np.nan)
    out["bb1_vol_ratio"] = (out["bb1_bw"] / out["bb1_bw"].rolling(bb_lb).mean().replace(0, np.nan)).fillna(1.0)

    out["bb2_mid"] = out["Open"].rolling(cfg["bb2Period"]).mean()
    std2 = out["Open"].rolling(cfg["bb2Period"]).std(ddof=0)
    out["bb2_upper"] = out["bb2_mid"] + cfg["bb2Std"] * std2
    out["bb2_lower"] = out["bb2_mid"] - cfg["bb2Std"] * std2
    out["bb2_bw"] = (out["bb2_upper"] - out["bb2_lower"]) / out["bb2_mid"].replace(0, np.nan)
    out["bb2_squeeze"] = out["bb2_bw"] < (out["bb2_bw"].rolling(bb_lb).mean() * 0.85)

    c_rng = (out["High"] - out["Low"]).replace(0, np.nan)
    body = (out["Close"] - out["Open"]).abs()
    up_w = out["High"] - out[["Open", "Close"]].max(axis=1)
    dn_w = out[["Open", "Close"]].min(axis=1) - out["Low"]

    out["candle_size_mult"] = (c_rng / c_rng.rolling(c_lb).mean().replace(0, np.nan)).fillna(1.0)
    out["body_ratio"] = (body / c_rng).fillna(0.0)
    out["upper_wick_ratio"] = (up_w / c_rng).fillna(0.0)
    out["lower_wick_ratio"] = (dn_w / c_rng).fillna(0.0)
    out["is_bull"] = out["Close"] > out["Open"]
    out["is_bear"] = out["Close"] < out["Open"]
    out["is_doji"] = out["body_ratio"] <= 0.20
    out["is_bull_pinbar"] = (out["lower_wick_ratio"] >= 0.55) & (out["upper_wick_ratio"] <= 0.20)
    out["is_bear_pinbar"] = (out["upper_wick_ratio"] >= 0.55) & (out["lower_wick_ratio"] <= 0.20)
    prev_bull = out["is_bull"].shift(1, fill_value=False)
    prev_bear = out["is_bear"].shift(1, fill_value=False)
    out["is_bull_engulf"] = out["is_bull"] & prev_bear & (out["Close"] > out["Open"].shift(1)) & (out["Open"] <= out["Close"].shift(1))
    out["is_bear_engulf"] = out["is_bear"] & prev_bull & (out["Close"] < out["Open"].shift(1)) & (out["Open"] >= out["Close"].shift(1))
    return out


def _fit_trendline(df: pd.DataFrame, end_idx: int, lookback: int, pivot_w: int) -> dict:
    """현재 봉(end_idx)을 제외한 직전 lookback봉으로 추세선을 맞추고 현재 봉 위치로 연장"""
    sub = df.iloc[max(0, end_idx - lookback): end_idx]
    n = len(sub)
    hi, lo = sub["High"].to_numpy(), sub["Low"].to_numpy()
    phx, phy, plx, ply = [], [], [], []
    for k in range(pivot_w, n - pivot_w):
        if hi[k] == hi[k - pivot_w: k + pivot_w + 1].max():
            phx.append(k); phy.append(float(hi[k]))
        if lo[k] == lo[k - pivot_w: k + pivot_w + 1].min():
            plx.append(k); ply.append(float(lo[k]))
    if len(phx) < 2 and n >= 10:
        h = n // 2
        i1, i2 = int(np.argmax(hi[:h])), h + int(np.argmax(hi[h:]))
        phx, phy = [i1, i2], [float(hi[i1]), float(hi[i2])]
    if len(plx) < 2 and n >= 10:
        h = n // 2
        i1, i2 = int(np.argmin(lo[:h])), h + int(np.argmin(lo[h:]))
        plx, ply = [i1, i2], [float(lo[i1]), float(lo[i2])]

    # x 좌표: 0..n-1 = 직전 봉들, n = 현재(신호) 봉
    out = {"lookback": n, "res_now": None, "sup_now": None, "res_line": None, "sup_line": None}
    if len(phx) >= 2:
        sl, ic = np.polyfit(phx[-3:], phy[-3:], 1)
        out["res_now"] = float(sl * n + ic)
        out["res_line"] = (int(phx[0]), float(sl * phx[0] + ic), n, out["res_now"])
    if len(plx) >= 2:
        sl, ic = np.polyfit(plx[-3:], ply[-3:], 1)
        out["sup_now"] = float(sl * n + ic)
        out["sup_line"] = (int(plx[0]), float(sl * plx[0] + ic), n, out["sup_now"])
    return out


def compute_multi_boxes(df_m5: pd.DataFrame, prev_day: pd.Series, idx_m5: int, spec: dict, tz_name: str, wins: dict) -> dict:
    """모든 박스는 현재(신호) 봉을 제외한 직전 봉으로 계산"""
    ny_tz = ZoneInfo(tz_name)
    ts = df_m5.index[idx_m5]
    ts_ny = (ts.tz_localize("UTC") if ts.tzinfo is None else ts).tz_convert(ny_tz)
    cur_d = ts_ny.date()

    pd_hi, pd_lo = float(prev_day["High"]), float(prev_day["Low"])

    mac_s = df_m5.iloc[max(0, idx_m5 - wins["macroBoxBars"]): idx_m5]
    mic_s = df_m5.iloc[max(0, idx_m5 - wins["microBoxBars"]): idx_m5]
    mac_hi, mac_lo = float(mac_s["High"].max()), float(mac_s["Low"].min())
    mic_hi, mic_lo = float(mic_s["High"].max()), float(mic_s["Low"].min())

    start_m = int(spec.get("boxStartHourNY", 9)) * 60 + int(spec.get("boxStartMinNY", 30))
    lo_i = max(0, idx_m5 - 300)  # 하루(288봉) 이내만 보면 충분
    sub_t = df_m5.iloc[lo_i:idx_m5]
    idx_t = (sub_t.index.tz_localize("UTC") if sub_t.index.tzinfo is None else sub_t.index).tz_convert(ny_tz)
    mins = idx_t.hour * 60 + idx_t.minute
    mask = (idx_t.date == cur_d) & (mins >= start_m) & (mins < start_m + 60)
    ob = sub_t[mask]
    ob_ok = len(ob) >= 3
    ob_hi, ob_lo = (float(ob["High"].max()), float(ob["Low"].min())) if ob_ok else (mic_hi, mic_lo)

    ratio = round((mic_hi - mic_lo) / max(mac_hi - mac_lo, 1e-6), 3)
    return {
        "prev_day_high": pd_hi, "prev_day_low": pd_lo, "prev_day_mid": (pd_hi + pd_lo) / 2.0,
        "macro_box_high": mac_hi, "macro_box_low": mac_lo, "macro_box_mid": (mac_hi + mac_lo) / 2.0,
        "micro_box_high": mic_hi, "micro_box_low": mic_lo, "micro_box_mid": (mic_hi + mic_lo) / 2.0,
        "opening_box_high": ob_hi, "opening_box_low": ob_lo, "opening_box_mid": (ob_hi + ob_lo) / 2.0,
        "opening_box_bars": int(len(ob)), "opening_box_fallback_micro": not ob_ok,
        "micro_vs_macro_box_ratio": ratio,
        "box_relation": "단기 박스 압축(응축)" if ratio <= 0.35 else "단기 박스 확장",
    }


def _wait(symbol, price, msg, wins):
    return ComprehensiveReport(symbol, "WAIT", 0, "macro", price, price, price, price, 2001, msg, {}, wins, {}, {})


def decide_direction(l_sc: int, s_sc: int, guards: dict, min_sc: int | None = None) -> str:
    """종합 점수 → 방향 (실매매·백테스트 공용)"""
    m = int(guards["minComprehensiveScore"]) if min_sc is None else int(min_sc)
    if l_sc >= m and l_sc > s_sc and guards["allowLong"]:
        return "BUY"
    if s_sc >= m and s_sc > l_sc and guards["allowShort"]:
        return "SELL"
    return "WAIT"


def preenrich(df_m5: pd.DataFrame, df_h1: pd.DataFrame, scfg: dict) -> dict:
    """백테스트용: 지표는 모두 과거 봉만 쓰는 rolling 계산이라 전체를 한 번에 계산해도 결과가 같음"""
    wins = resolve_effective_windows(scfg)
    ca = scfg["chartAnalysis"]
    return {"m5": enrich_timeframe(df_m5, ca, wins), "h1": enrich_timeframe(df_h1, ca, wins)}


def analyze_comprehensive(symbol: str, df_m5_raw: pd.DataFrame, df_h1_raw: pd.DataFrame, df_d1_raw: pd.DataFrame, scfg: dict, idx_m5: int, pre: dict | None = None) -> ComprehensiveReport:
    wins = resolve_effective_windows(scfg)
    ca, guards, mm, wc = scfg["chartAnalysis"], scfg["globalGuards"], scfg["moneyManagement"], scfg["windowControls"]
    spec = guards["symbolSpecs"].get(symbol, {})
    p = float(df_m5_raw["Close"].iloc[idx_m5])

    h1_raw, d1_raw, d1_cur = align_higher_timeframes(df_m5_raw, df_h1_raw, df_d1_raw, idx_m5)
    if idx_m5 + 1 < wins["minFetchM5"] or len(h1_raw) < wins["minFetchH1"] or len(d1_raw) < wins["minFetchD1"]:
        return _wait(symbol, p, f"최소 확보 봉 수 미달 (M5={idx_m5 + 1}, H1={len(h1_raw)}, D1={len(d1_raw)})", wins)

    if pre is not None:
        df_m5 = pre["m5"]
        df_h1 = pre["h1"].iloc[: len(h1_raw)]
    else:
        df_m5 = enrich_timeframe(df_m5_raw.iloc[: idx_m5 + 1], ca, wins)
        df_h1 = enrich_timeframe(h1_raw, ca, wins)

    row, prev = df_m5.iloc[idx_m5], df_m5.iloc[idx_m5 - 1]
    price = float(row["Close"])

    req_mode = wc.get("analysisZoomMode", "auto").lower()
    vol_r, size_m = float(row["bb1_vol_ratio"]), float(row["candle_size_mult"])
    thr = float(wc["autoMicroVolatilityThreshold"])
    active_zoom = req_mode if req_mode in ("macro", "micro") else ("micro" if (vol_r >= thr or size_m >= thr) else "macro")

    # 1) 전후 기간: 전일 확정 일봉 + 당일 시가 / 확정 H1 두 봉
    d1_p = d1_raw.iloc[-1]
    d1_cur_open = float(d1_cur["Open"]) if d1_cur is not None else float(d1_p["Close"])
    d1_bull = bool(d1_p["Close"] > d1_p["Open"]) and price > d1_cur_open
    d1_bear = bool(d1_p["Close"] < d1_p["Open"]) and price < d1_cur_open
    h1_c, h1_p = df_h1.iloc[-1], df_h1.iloc[-2]
    h1_bull = float(h1_c["Close"]) > float(h1_p["Close"]) and (pd.isna(h1_c["sma20"]) or float(h1_c["Close"]) >= float(h1_c["sma20"]))
    h1_bear = float(h1_c["Close"]) < float(h1_p["Close"]) and (pd.isna(h1_c["sma20"]) or float(h1_c["Close"]) <= float(h1_c["sma20"]))

    # 2) 볼린저 2종
    dbb_up = bool(price > row["bb1_upper"] and price > row["bb2_upper"] and prev["Close"] <= prev["bb1_upper"])
    dbb_dn = bool(price < row["bb1_lower"] and price < row["bb2_lower"] and prev["Close"] >= prev["bb1_lower"])

    # 밴드 반전형(강의 A 05:34·2강 1:50 해석): 두 하단 접촉 + 긴 아래꼬리 → 매수 / 두 상단 접촉 + 긴 윗꼬리 → 매도
    # 또는 직전 봉이 두 밴드를 이탈·접촉하고 현재 봉이 반대색으로 밴드 안에서 마감(다음 봉 확인)
    # 꼬리 기준(reversalMinWickRatio)은 강의에 수치가 없어 G1의 긴 꼬리 기준 0.40을 기본값으로 둠
    rev_w = float(ca.get("reversalMinWickRatio", 0.40))
    touch_lo = lambda r: bool(r["Low"] <= r["bb1_lower"] and r["Low"] <= r["bb2_lower"])
    touch_hi = lambda r: bool(r["High"] >= r["bb1_upper"] and r["High"] >= r["bb2_upper"])
    rev_up = bool(price > row["bb1_lower"] and (
        (touch_lo(row) and float(row["lower_wick_ratio"]) >= rev_w) or (touch_lo(prev) and bool(row["is_bull"]))))
    rev_dn = bool(price < row["bb1_upper"] and (
        (touch_hi(row) and float(row["upper_wick_ratio"]) >= rev_w) or (touch_hi(prev) and bool(row["is_bear"]))))
    band_mode = str(ca.get("bandSignalMode", "breakout")).lower()
    if band_mode == "reversal":
        band_up, band_dn = rev_up, rev_dn
    elif band_mode == "both":
        band_up, band_dn = dbb_up or rev_up, dbb_dn or rev_dn
    else:
        band_up, band_dn = dbb_up, dbb_dn
    band_lbl_up = "더블비 상방 돌파" if dbb_up and band_mode != "reversal" else "두 하단 반전"
    band_lbl_dn = "더블비 하방 이탈" if dbb_dn and band_mode != "reversal" else "두 상단 반전"
    tfw = {"D1": 12, "H1": 13, **spec.get("tfWeights", {})}

    # S1: 5분 120이평 눌림 반등
    s1_up = bool(price > row["sma120"] and prev["Close"] > prev["sma120"] and row["Low"] <= row["sma120"] * 1.0015 and row["is_bull"])
    s1_dn = bool(price < row["sma120"] and prev["Close"] < prev["sma120"] and row["High"] >= row["sma120"] * 0.9985 and row["is_bear"])

    # 3) 이중 추세선 (현재 봉 제외 후 연장)
    tl_mac = _fit_trendline(df_m5, idx_m5, wins["macroTrendlineBars"], ca["macroPivotWindow"])
    tl_mic = _fit_trendline(df_m5, idx_m5, wins["microTrendlineBars"], ca["microPivotWindow"])
    tla = tl_mic if active_zoom == "micro" else tl_mac
    tl_up = (tla["res_now"] is not None and price > tla["res_now"] and float(prev["Close"]) <= tla["res_now"]) or (tla["sup_now"] is not None and float(row["Low"]) <= tla["sup_now"] * 1.0015 and price > tla["sup_now"] and bool(row["is_bull"]))
    tl_dn = (tla["sup_now"] is not None and price < tla["sup_now"] and float(prev["Close"]) >= tla["sup_now"]) or (tla["res_now"] is not None and float(row["High"]) >= tla["res_now"] * 0.9985 and price < tla["res_now"] and bool(row["is_bear"]))

    # 4) 다중 박스 (현재 봉 제외)
    boxes = compute_multi_boxes(df_m5, d1_p, idx_m5, spec, guards["timezone"], wins)
    r_hi = boxes["micro_box_high"] if active_zoom == "micro" else boxes["opening_box_high"]
    r_lo = boxes["micro_box_low"] if active_zoom == "micro" else boxes["opening_box_low"]
    b_up = (price > r_hi and float(prev["Close"]) <= r_hi) or (float(row["Low"]) <= r_hi * 1.002 and price >= r_hi and bool(row["is_bull"]))
    b_dn = (price < r_lo and float(prev["Close"]) >= r_lo) or (float(row["High"]) >= r_lo * 0.998 and price <= r_lo and bool(row["is_bear"]))

    # 5) 캔들 크기·꼬리
    body_r, up_w, dn_w = float(row["body_ratio"]), float(row["upper_wick_ratio"]), float(row["lower_wick_ratio"])
    l_sc, s_sc, l_rs, s_rs = 0, 0, [], []

    if d1_bull and tfw["D1"]: l_sc += tfw["D1"]; l_rs.append("D1 양봉·시가위")
    if h1_bull and tfw["H1"]: l_sc += tfw["H1"]; l_rs.append("H1 상승")
    if d1_bear and tfw["D1"]: s_sc += tfw["D1"]; s_rs.append("D1 음봉·시가아래")
    if h1_bear and tfw["H1"]: s_sc += tfw["H1"]; s_rs.append("H1 하락")
    if band_up: l_sc += 25; l_rs.append(band_lbl_up)
    elif s1_up: l_sc += 15; l_rs.append("S1 120이평 눌림 반등")
    if band_dn: s_sc += 25; s_rs.append(band_lbl_dn)
    elif s1_dn: s_sc += 15; s_rs.append("S1 120이평 저항 반락")
    if tl_up: l_sc += 15; l_rs.append(f"{active_zoom.upper()} 추세선 돌파/지지")
    if tl_dn: s_sc += 15; s_rs.append(f"{active_zoom.upper()} 추세선 이탈/저항")
    if b_up or (price > boxes["prev_day_mid"] and price > boxes["macro_box_mid"]): l_sc += 15 if b_up else 8; l_rs.append("박스 돌파/리테스트" if b_up else "박스 우위")
    if b_dn or (price < boxes["prev_day_mid"] and price < boxes["macro_box_mid"]): s_sc += 15 if b_dn else 8; s_rs.append("박스 이탈/리테스트" if b_dn else "박스 하방 우위")
    if bool(row["is_bull"]) and body_r >= ca["minBreakoutBodyRatio"] and up_w <= ca["maxBreakoutWickRatio"]: l_sc += 20 if size_m >= ca["minStrongCandleSizeMult"] else 14; l_rs.append(f"강한 양봉({size_m:.1f}x)")
    elif bool(row["is_bull_pinbar"]) or bool(row["is_bull_engulf"]): l_sc += 16; l_rs.append("양봉 반전캔들")
    if up_w > 0.40: l_sc -= 20; l_rs.append("긴 윗꼬리(가짜 돌파) 감점")
    if bool(row["is_bear"]) and body_r >= ca["minBreakoutBodyRatio"] and dn_w <= ca["maxBreakoutWickRatio"]: s_sc += 20 if size_m >= ca["minStrongCandleSizeMult"] else 14; s_rs.append(f"강한 음봉({size_m:.1f}x)")
    elif bool(row["is_bear_pinbar"]) or bool(row["is_bear_engulf"]): s_sc += 16; s_rs.append("음봉 반전캔들")
    if dn_w > 0.40: s_sc -= 20; s_rs.append("긴 아래꼬리(가짜 이탈) 감점")

    direction = decide_direction(l_sc, s_sc, guards)
    sl, tp1, tp2, summary = price, price, price, "종합 점수 미달 - 관망"
    if direction == "BUY":
        # 전봉 손절 = 신호 완성봉 저점 (미사용 시 최근 11봉 스윙 저점)
        sl = float(row["Low"]) if mm["usePrevCandleStop"] else float(df_m5["Low"].iloc[max(0, idx_m5 - 10): idx_m5 + 1].min())
        risk = max(price - sl, price * 0.0005)
        tp1, tp2 = price + risk * mm["tp1RR"], price + risk * mm["tp2RR"]
        summary = " + ".join(l_rs)
    elif direction == "SELL":
        sl = float(row["High"]) if mm["usePrevCandleStop"] else float(df_m5["High"].iloc[max(0, idx_m5 - 10): idx_m5 + 1].max())
        risk = max(sl - price, price * 0.0005)
        tp1, tp2 = price - risk * mm["tp1RR"], price - risk * mm["tp2RR"]
        summary = " + ".join(s_rs)

    details = {
        "version": "G1", "signal_bar_utc": str(df_m5.index[idx_m5]), "active_zoom_mode": active_zoom, "effective_windows": wins,
        "timeframe_alignment": {"weights": tfw, "D1_bull": d1_bull, "D1_bear": d1_bear, "H1_bull": h1_bull, "H1_bear": h1_bear},
        "bollinger": {"mode": band_mode, "double_bb_up": dbb_up, "double_bb_down": dbb_dn, "reversal_up": rev_up, "reversal_down": rev_dn, "squeeze": bool(row["bb2_squeeze"]), "vol_ratio": round(vol_r, 2)},
        "s1_sma120_pullback": {"long": s1_up, "short": s1_dn},
        "trendlines": {"macro_res": tl_mac["res_now"], "macro_sup": tl_mac["sup_now"], "micro_res": tl_mic["res_now"], "micro_sup": tl_mic["sup_now"]},
        "boxes": boxes,
        "candle": {"compare_bars": wins["candleCompareBars"], "size_mult": round(size_m, 2), "body_ratio": round(body_r, 2), "up_wick": round(up_w, 2), "dn_wick": round(dn_w, 2)},
        "scores": {"long_score": l_sc, "short_score": s_sc},
    }
    return ComprehensiveReport(symbol, direction, max(l_sc, s_sc), active_zoom, price, sl, tp1, tp2, 2001, summary, details, wins, {"macro": tl_mac, "micro": tl_mic}, boxes)
