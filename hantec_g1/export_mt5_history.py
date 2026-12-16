"""
한텍 MT5 과거 시세 내보내기 (백테스트용, Windows + 한텍 MT5 터미널 필요)

사용:
  .venv\\Scripts\\python export_mt5_history.py --symbols US100,XAUUSD --from 2026-01-01 --to 2026-12-15

결과: data/{SYMBOL}_{M5|H1|D1}.csv
  열: Datetime(UTC), Open, High, Low, Close, Volume, Spread(포인트), Point
  - MT5 봉 시각(서버 시간)을 UTC로 변환해 저장 (MT5_SERVER_UTC_OFFSET_HOURS 또는 자동 감지)
  - MT5 '차트 최대 봉 수' 설정보다 오래된 M5는 받아지지 않을 수 있습니다 (도구 → 옵션 → 차트)
"""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv

from mt5_broker import HantecMT5Broker, mt5

load_dotenv()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--symbols", default="US100,XAUUSD")
    p.add_argument("--from", dest="dfrom", required=True, help="YYYY-MM-DD (UTC)")
    p.add_argument("--to", dest="dto", required=True, help="YYYY-MM-DD (UTC)")
    p.add_argument("--out", default="data")
    a = p.parse_args()

    scfg = json.loads(Path("strategies_config.json").read_text(encoding="utf-8"))
    br = HantecMT5Broker(scfg)
    br.mode = "DRY_RUN"
    if not br.ensure_connected():
        raise SystemExit("MT5 연결 실패: MT5 터미널 실행·로그인 상태와 .env의 MT5_PATH를 확인하세요.")
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    t0 = datetime.strptime(a.dfrom, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    t1 = datetime.strptime(a.dto, "%Y-%m-%d").replace(tzinfo=timezone.utc)

    try:
        for sym in [s.strip() for s in a.symbols.split(",") if s.strip()]:
            mt5.symbol_select(sym, True)
            br._update_server_offset(sym)
            if br.server_offset_sec is None:
                raise SystemExit("서버 시간대 감지 실패: .env에 MT5_SERVER_UTC_OFFSET_HOURS를 넣어 주세요.")
            info = mt5.symbol_info(sym)
            off = br.server_offset_sec
            for name, tf in (("M5", mt5.TIMEFRAME_M5), ("H1", mt5.TIMEFRAME_H1), ("D1", mt5.TIMEFRAME_D1)):
                # 요청 구간도 서버 시간 기준이므로 오프셋만큼 이동
                rates = mt5.copy_rates_range(sym, tf, datetime.fromtimestamp(t0.timestamp() + off, timezone.utc),
                                             datetime.fromtimestamp(t1.timestamp() + off, timezone.utc))
                if rates is None or len(rates) == 0:
                    print(f"[경고] {sym} {name}: 데이터 없음 ({mt5.last_error()})")
                    continue
                df = pd.DataFrame(rates)
                df["Datetime"] = pd.to_datetime(df["time"] - off, unit="s", utc=True)
                df = df.rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close",
                                        "tick_volume": "Volume", "spread": "Spread"})
                df["Point"] = info.point
                f = out / f"{sym}_{name}.csv"
                df[["Datetime", "Open", "High", "Low", "Close", "Volume", "Spread", "Point"]].to_csv(f, index=False)
                print(f"{sym} {name}: {len(df)}봉 → {f}  (서버 UTC{off / 3600:+.0f}h)")
    finally:
        br.disconnect()


if __name__ == "__main__":
    main()
