"""
한텍 선물 자동매매 (G1) — 4패널(D1 + H1 + M5 Macro + M5 Micro) 차트 PNG 렌더러
"""
from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd


def _draw_candles(ax, df_sub: pd.DataFrame):
    sub = df_sub.reset_index(drop=True)
    for x, r in sub.iterrows():
        c = "#16a34a" if r["Close"] >= r["Open"] else "#dc2626"
        ax.plot([x, x], [r["Low"], r["High"]], color=c, linewidth=0.85)
        ax.bar(x, max(abs(r["Close"] - r["Open"]), 1e-6), bottom=min(r["Open"], r["Close"]), width=0.6, color=c, alpha=0.85)
    return sub


def _overlay(ax, sub: pd.DataFrame, report, tl: dict, box_hi: float, box_lo: float, box_lbl: str):
    ax.plot(sub.index, sub["sma20"], color="#f59e0b", linewidth=1.0, label="SMA20")
    ax.plot(sub.index, sub["sma120"], color="#2563eb", linewidth=1.2, label="SMA120")
    ax.plot(sub.index, sub["bb1_upper"], color="#64748b", linestyle="--", linewidth=0.8, label="BB(20,2)")
    ax.plot(sub.index, sub["bb1_lower"], color="#64748b", linestyle="--", linewidth=0.8)
    ax.plot(sub.index, sub["bb2_upper"], color="#9333ea", linestyle=":", linewidth=1.0, label="BB(4,4 Open)")
    ax.plot(sub.index, sub["bb2_lower"], color="#9333ea", linestyle=":", linewidth=1.0)
    ax.axhspan(box_lo, box_hi, color="#38bdf8", alpha=0.10, label=box_lbl)
    off = len(sub) - tl.get("lookback", len(sub))
    if tl.get("res_line"):
        x1, y1, x2, y2 = tl["res_line"]
        ax.plot([max(0, x1 + off), max(0, x2 + off)], [y1, y2], color="#e11d48", linewidth=1.2, label="Res TL")
    if tl.get("sup_line"):
        x1, y1, x2, y2 = tl["sup_line"]
        ax.plot([max(0, x1 + off), max(0, x2 + off)], [y1, y2], color="#059669", linewidth=1.2, label="Sup TL")
    ax.axhline(report.entry_price, color="#0f172a", linewidth=0.9)
    ax.axhline(report.stop_loss, color="#dc2626", linestyle="-.", linewidth=1.0)
    ax.axhline(report.tp1, color="#16a34a", linestyle="-.", linewidth=1.0)
    ax.legend(loc="upper left", fontsize=6.8, ncol=3)
    ax.grid(True, alpha=0.25)


def render_mtf_chart(df_m5: pd.DataFrame, df_h1: pd.DataFrame, df_d1: pd.DataFrame, idx_m5: int, report, out_path: Path) -> Path:
    wins = report.effective_windows
    fig, axes = plt.subplots(2, 2, figsize=(13, 8.5), dpi=120)
    d1_sub = _draw_candles(axes[0, 0], df_d1.tail(25))
    if "sma20" in d1_sub: axes[0, 0].plot(d1_sub.index, d1_sub["sma20"], color="#f59e0b", linewidth=1.0)
    axes[0, 0].set_title(f"Hantec G1 | {report.symbol} D1"); axes[0, 0].grid(True, alpha=0.25)

    h1_sub = _draw_candles(axes[0, 1], df_h1.tail(40))
    if "sma20" in h1_sub: axes[0, 1].plot(h1_sub.index, h1_sub["sma20"], color="#f59e0b", linewidth=1.0)
    axes[0, 1].set_title(f"Hantec G1 | {report.symbol} H1"); axes[0, 1].grid(True, alpha=0.25)

    mac_b = wins["chartMacroViewBars"]
    mac_sub = _draw_candles(axes[1, 0], df_m5.iloc[max(0, idx_m5 - mac_b + 1): idx_m5 + 1])
    _overlay(axes[1, 0], mac_sub, report, report.trendlines["macro"], report.boxes["macro_box_high"], report.boxes["macro_box_low"], f"MacroBox({wins['macroBoxBars']})")
    axes[1, 0].set_title(f"M5 MACRO ({mac_b} bars) | Active={report.active_zoom_mode.upper()}")

    mic_b = wins["chartMicroViewBars"]
    mic_sub = _draw_candles(axes[1, 1], df_m5.iloc[max(0, idx_m5 - mic_b + 1): idx_m5 + 1])
    _overlay(axes[1, 1], mic_sub, report, report.trendlines["micro"], report.boxes["micro_box_high"], report.boxes["micro_box_low"], f"MicroBox({wins['microBoxBars']})")
    axes[1, 1].set_title(f"M5 MICRO ({mic_b} bars) | {report.direction} Score {report.score}")

    fig.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path)
    plt.close(fig)
    return out_path
