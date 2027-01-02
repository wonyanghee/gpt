"""MT5 응답 점검. 주문을 보내지 않고, 실제 터미널의 응답이 봇의 전제와 맞는지만 확인한다.

    python check_mt5.py               # 점검 결과를 화면과 logs/mt5_check.txt 에 남긴다
    python check_mt5.py --watch 60    # 점검 뒤 60초 동안 2초마다 연결 상태와 포지션 조회 응답을 출력

설정은 config.yaml, 없으면 config.example.yaml 을 읽기만 한다. 계좌 번호, 이름, 잔고는 출력하지 않는다.
"""
from __future__ import annotations

import argparse
import difflib
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from bot.broker import MT5_OK, BrokerError, MT5Broker
from bot.config import BotConfig, ConfigError, SymbolConfig, config_from_dict
from bot.indicators import tf_minutes
from bot.strategies import make_strategy

HERE = Path(__file__).resolve().parent
OK, DIFF, ASK = "맞음", "다름", "확인 필요"
MIN_PACKAGE = (5, 0, 45)  # requirements.txt 와 같은 값
NO_SUCH_SYMBOL = "NO_SUCH_SYMBOL_CHECK"
WATCH_STEP = 2.0
# 브로커마다 다르게 부르는 이름. 종목을 못 찾았을 때 후보를 고르는 데만 쓴다
ALIASES = (("US100", "NAS100", "NASDAQ", "USTEC", "UT100", "NDX", "NQ"), ("XAU", "GOLD", "GC"))

NOTICE = """이 점검은 주문을 보내지 않습니다. 설정의 종목을 MT5 '종합시세' 창에 추가할 수는 있습니다."""
HELP = """MT5 에 연결하지 못했습니다. 아래를 확인하고 다시 실행하세요.
  1. Windows PC 에서 실행하고 있는지 (MetaTrader5 패키지는 Windows 전용)
  2. 패키지 설치: python -m pip install MetaTrader5
  3. MT5 터미널을 실행하고 계좌(데모 권장)에 로그인했는지
  4. MT5 가 여러 개면 설정의 mt5.terminal_path 에 terminal64.exe 경로를 적었는지
  5. 환경변수 MT5_LOGIN / MT5_PASSWORD / MT5_SERVER 를 쓴다면 값이 맞는지"""


class ReadOnlyMT5:
    """MetaTrader5 모듈을 감싸 주문 함수를 막는다. 이 스크립트는 모듈을 이것으로만 부른다."""

    def __init__(self, module):
        self._module = module

    def __getattr__(self, name):
        if name == "order_send":
            raise BrokerError("점검 스크립트는 주문을 보내지 않습니다")
        return getattr(self._module, name)


class Report:
    """화면과 파일에 함께 쓴다. 중간에 멈춰도 그때까지의 결과가 파일에 남는다."""

    def __init__(self, path: Path):
        self.path = path
        self.counts = {OK: 0, DIFF: 0, ASK: 0}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.file = path.open("w", encoding="utf-8-sig")
        except OSError as exc:
            self.file = None
            print(f"결과 파일을 열 수 없어 화면에만 출력합니다: {exc}")

    def line(self, text: str = "") -> None:
        print(text, flush=True)
        if self.file:
            self.file.write(text + "\n")
            self.file.flush()

    def item(self, name: str, value, verdict: str, note: str = "") -> None:
        self.counts[verdict] += 1
        self.line(f"  [{verdict}] {name}: {value}" + (f" - {note}" if note else ""))

    def check(self, name: str, fn) -> None:
        """fn() 은 (값, 판정, 설명). 실패해도 다음 항목으로 넘어간다."""
        try:
            value, verdict, note = fn()
        except Exception as exc:
            value, verdict, note = "점검하지 못함", ASK, f"{type(exc).__name__}: {exc}"
        self.item(name, value, verdict, note)

    def close(self) -> None:
        if self.file:
            self.file.close()


def read_config(path: Path) -> BotConfig:
    """설정을 읽기만 한다. 점검은 주문을 보내지 않으므로 메모리에서 항상 드라이런으로 바꿔 검증한다."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return config_from_dict({**raw, "mode": {"dry_run": True}}, base_dir=path.resolve().parent)


def kind(rows) -> str:
    if rows is None:
        return "None"
    return f"{len(rows)}건" if len(rows) else "빈 목록"


def need(value, what: str, mt5):
    if value is None:
        raise BrokerError(f"{what} 가 None, last_error={mt5.last_error()}")
    return value


# -- 1. 터미널 --------------------------------------------------------------------------
def check_terminal(rep: Report, mt5) -> None:
    rep.line("\n[1] 터미널")

    def info():
        return need(mt5.terminal_info(), "terminal_info", mt5)

    def connected():
        v = info().connected
        return v, OK if v else DIFF, "" if v else "터미널이 거래 서버와 끊겨 있습니다. 아래 결과도 믿기 어렵습니다"

    def allowed():
        v = info().trade_allowed
        return v, OK if v else DIFF, "" if v else "도구 > 옵션 > 전문가 조언자 > 알고리즘 매매 허용을 켜야 봇이 주문할 수 있습니다"

    def api():
        v = info().tradeapi_disabled
        return v, DIFF if v else OK, "켜져 있으면 파이썬 주문이 거부됩니다" if v else ""

    def package():
        v = str(mt5.__version__)
        ok = tuple(int(x) for x in v.split(".")[:3]) >= MIN_PACKAGE
        return v, OK if ok else DIFF, f"봇은 {'.'.join(map(str, MIN_PACKAGE))} 이상 필요"

    def version():
        return need(mt5.version(), "version", mt5), ASK, "봇이 정한 기준이 없습니다. 기록용"

    rep.check("서버 연결(connected)", connected)
    rep.check("알고리즘 매매 허용(trade_allowed)", allowed)
    rep.check("외부 파이썬 API 매매 금지(tradeapi_disabled)", api)
    rep.check("MetaTrader5 패키지 버전", package)
    rep.check("터미널 버전", version)


# -- 2. 계좌 ----------------------------------------------------------------------------
def check_account(rep: Report, mt5) -> None:
    rep.line("\n[2] 계좌 (번호, 이름, 잔고는 출력하지 않음)")

    def info():
        return need(mt5.account_info(), "account_info", mt5)

    def mode():
        v = info().trade_mode
        name = {0: "데모", 1: "대회", 2: "실계좌"}.get(v, "알 수 없음")
        return f"{v} ({name})", OK if v == 0 else ASK, "" if v == 0 else "먼저 데모 계좌에서 확인하세요"

    def margin():
        v = info().margin_mode
        name = {0: "네팅", 1: "거래소(네팅)", 2: "헤징"}.get(v, "알 수 없음")
        return f"{v} ({name})", OK if v == 2 else ASK, "" if v == 2 else (
            "봇은 헤징 계좌 흉내로만 시험했습니다. 네팅은 같은 종목 포지션이 하나로 합쳐집니다")

    def currency():
        return info().currency, OK, "봇은 MT5 가 계좌 통화로 계산한 손익을 씁니다"

    rep.check("계좌 종류(trade_mode)", mode)
    rep.check("포지션 방식(margin_mode)", margin)
    rep.check("통화", currency)


# -- 3. 종목 ----------------------------------------------------------------------------
def similar_names(wanted: str, names: list[str], limit: int = 10) -> list[str]:
    """비슷한 종목 이름: 이름이 포함됨 → 같은 상품의 다른 이름 → 철자가 비슷함 순."""
    w = wanted.upper()
    group = next((g for g in ALIASES if any(a in w for a in g)), ())
    ranked = []
    for name in names:
        n = name.upper()
        ratio = difflib.SequenceMatcher(None, w, n).ratio()
        if w in n or (len(n) >= 3 and n in w):
            tier = 0
        elif any(a in n for a in group):
            tier = 1
        elif ratio >= 0.6:
            tier = 2
        else:
            continue
        ranked.append((tier, -ratio, name))
    return [name for *_, name in sorted(ranked)[:limit]]


def show_candidates(rep: Report, mt5, wanted: str) -> None:
    def names():
        found = similar_names(wanted, [s.name for s in need(mt5.symbols_get(), "symbols_get", mt5)])
        return ", ".join(found) or "없음", ASK, "브로커의 실제 종목명을 설정에 적으세요"

    rep.check("비슷한 이름 후보", names)


def find_symbol(rep: Report, broker: MT5Broker, sc: SymbolConfig):
    """봇이 쓸 종목 이름과 정보. 못 찾으면 후보를 출력하고 None."""
    mt5 = broker.mt5
    try:
        name = broker.resolve_symbol(sc)
        info = mt5.symbol_info(name)
        if info is None:
            raise BrokerError(f"{name} 없음, last_error={mt5.last_error()}")
        if not mt5.symbol_select(name, True):
            raise BrokerError(f"{name} 을 종합시세 창에 추가할 수 없음, last_error={mt5.last_error()}")
    except Exception as exc:
        rep.item("종목 존재", sc.symbol or f"{sc.root}*", DIFF, str(exc))
        show_candidates(rep, mt5, sc.symbol or sc.root)
        return None
    rep.item("종목 존재", name, OK)
    return name, mt5.symbol_info(name) or info


def check_symbol(rep: Report, broker: MT5Broker, cfg: BotConfig, sc: SymbolConfig, name: str, info) -> None:
    def expiry():
        t = info.expiration_time
        if not t:
            return f"{name}, 만기일 없음", ASK, "MT5 가 만기일을 주지 않습니다"
        day = datetime.fromtimestamp(t, tz=timezone.utc)
        left = (day - datetime.now(timezone.utc)).days
        value = f"{name}, 만기 {day:%Y-%m-%d} ({left}일 남음)"
        if sc.symbol:
            return value, ASK, "월물을 고정한 설정이라 자동으로 교체하지 않습니다"
        return value, OK, f"만기 {sc.roll_days_before_expiry}일 전에 다음 월물로 바꿉니다"

    def execution():
        v = info.trade_exemode
        label = {0: "요청", 1: "즉시", 2: "시장", 3: "거래소"}.get(v, "알 수 없음")
        return f"{v} ({label} 체결)", OK if v in (1, 2) else ASK, "" if v in (1, 2) else (
            "주문이 바로 체결되지 않고 '접수'로만 답할 수 있습니다")

    def filling():
        flags = info.filling_mode
        chosen = broker._filling(info)
        label = {broker.mt5.ORDER_FILLING_FOK: "FOK", broker.mt5.ORDER_FILLING_IOC: "IOC"}.get(chosen, "RETURN")
        value = f"filling_mode={flags}, 봇이 쓸 방식 {label}"
        if label != "RETURN":
            return value, OK, ""
        if info.trade_exemode == 2:
            return value, DIFF, "시장 체결 종목은 RETURN 을 받지 않습니다"
        return value, ASK, "FOK, IOC 가 모두 허용되지 않는 종목입니다"

    def volume():
        vmin, step, vmax = info.volume_min, info.volume_step, info.volume_max
        value = f"최소 {vmin}, 단위 {step}, 최대 {vmax}"
        if not (vmin > 0 and step > 0):
            return value, DIFF, "수량 정보가 올바르지 않습니다"
        if cfg.risk.sizing != "fixed":
            return value, OK, "수량은 위험 비율로 계산합니다"
        actual = broker._normalize_volume(info, sc.lot)
        same = abs(actual - sc.lot) < 1e-9
        return value, OK if same else DIFF, f"설정 lot {sc.lot}" + ("" if same else f" 은 실제로 {actual} 로 주문됩니다")

    def stops():
        level = info.trade_stops_level
        return (f"{level} 포인트 (가격 {level * info.point:g})", OK,
                "손절가가 이보다 가까우면 봇이 이 거리까지 벌립니다" if level else "")

    def contract():
        v, mine = info.trade_contract_size, sc.backtest.contract_size
        same = abs(v - mine) < 1e-9
        return v, OK if same else DIFF, f"설정 backtest.contract_size {mine}" + (
            "" if same else ". 백테스트 금액이 달라집니다(실제 주문 수량 계산에는 쓰지 않음)")

    def spread():
        tick = broker.get_tick(name)
        if not (tick.bid > 0 and tick.ask > 0):
            return f"bid {tick.bid}, ask {tick.ask}", ASK, "받은 호가가 없습니다. 장이 열렸을 때 다시 확인하세요"
        points = (tick.ask - tick.bid) / info.point
        limit = sc.max_spread_points
        if limit <= 0:
            return f"{points:.0f} 포인트", OK, "설정에서 스프레드 필터를 껐습니다"
        return f"{points:.0f} 포인트", OK if points <= limit else DIFF, f"설정 max_spread_points {limit:g}" + (
            "" if points <= limit else ". 지금 스프레드로는 진입하지 않습니다")

    if sc.is_futures:
        rep.check("선택될 월물", expiry)
    rep.check("체결 방식(trade_exemode)", execution)
    rep.check("주문 채움 방식", filling)
    rep.check("수량", volume)
    rep.check("최소 손절 거리", stops)
    rep.check("계약 크기", contract)
    rep.check("현재 스프레드", spread)


# -- 4. 조회 응답 --------------------------------------------------------------------------
def judge_query(rows, error) -> tuple[str, str]:
    """봇의 전제: 목록이 오면 성공, None 이면 last_error 로 '없음'과 '실패'를 가른다."""
    if rows is None and error[0] != MT5_OK:
        return DIFF, "조회 실패. 봇은 매매 판단을 멈추고 다음 사이클에 다시 조회합니다"
    if error[0] != MT5_OK:
        return ASK, "목록은 왔지만 오류 코드가 성공이 아닙니다"
    return OK, "봇은 '없음'으로 봅니다" if not (rows is not None and len(rows)) else ""


def check_queries(rep: Report, broker: MT5Broker, name: str | None) -> None:
    rep.line("\n[4] 조회 응답")
    mt5 = broker.mt5

    def result(rows):
        error = mt5.last_error()  # 다른 호출보다 먼저 읽어야 이 조회의 결과다
        return f"{kind(rows)}, last_error={error}", *judge_query(rows, error)

    def deals():
        now, note = datetime.now(timezone.utc), "서버 시각을 몰라 UTC 날짜로 조회"
        if name:
            try:
                now, note = broker.server_now(name), ""
            except Exception:
                pass
        start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
        value, verdict, why = result(mt5.history_deals_get(start, start + timedelta(days=1)))
        return value, verdict, ". ".join(x for x in (why, note) if x)

    def failing(call):
        def fn():
            answer = call()
            error = mt5.last_error()
            value = f"{'None' if answer is None else type(answer).__name__}, last_error={error}"
            if answer is not None:
                return value, ASK, "없는 종목인데 None 이 아닙니다"
            if error[0] == MT5_OK:
                return value, DIFF, "실패했는데 성공 코드입니다. 봇이 조회 실패와 '없음'을 구분하지 못할 수 있습니다"
            return value, OK, "실패가 오류 코드로 드러납니다"
        return fn

    rep.check("포지션 조회", lambda: result(mt5.positions_get()))
    rep.check("오늘 거래 내역 조회", deals)
    rep.check("없는 종목 정보 조회", failing(lambda: mt5.symbol_info(NO_SUCH_SYMBOL)))
    rep.check("없는 종목 호가 조회", failing(lambda: mt5.symbol_info_tick(NO_SUCH_SYMBOL)))
    rep.check("없는 종목 봉 조회", failing(lambda: mt5.copy_rates_from_pos(NO_SUCH_SYMBOL, mt5.TIMEFRAME_M15, 1, 10)))
    rep.check("실패 직후의 포지션 조회", lambda: result(mt5.positions_get()))


# -- 5. 시세 ----------------------------------------------------------------------------
def check_rates(rep: Report, broker: MT5Broker, cfg: BotConfig, sc: SymbolConfig, name: str) -> None:
    def bars(timeframe, count, minimum):
        def fn():
            df = broker.get_rates(name, timeframe, count)
            last = df.index[-1].to_pydatetime()
            value = f"{len(df)}건 (요청 {count}), 마지막 봉 {last:%Y-%m-%d %H:%M}"
            if last + timedelta(minutes=tf_minutes(timeframe)) > broker.server_now(name):
                return value, DIFF, "마지막 봉이 아직 완성되지 않았습니다. 봇은 완성된 봉만 와야 합니다"
            if len(df) < minimum:
                return value, DIFF, f"전략에 {minimum}건이 필요해 신호를 계산하지 않습니다"
            return value, OK if len(df) >= count or minimum else ASK, "" if len(df) >= count else "요청보다 적게 왔습니다"
        return fn

    def server_time():
        now = broker.server_now(name)
        if now.year <= 1970:
            return now, ASK, "받은 호가가 없습니다"
        utc = datetime.now(timezone.utc).replace(tzinfo=None)
        return f"{now:%Y-%m-%d %H:%M:%S}", OK, f"마지막 호가 시각. 지금 UTC 는 {utc:%Y-%m-%d %H:%M:%S}"

    warmup = max(make_strategy(s, cfg.params_for(sc, s)).warmup_bars() for s in sc.strategies)
    rep.check(f"{sc.timeframe} 봉", bars(sc.timeframe, sc.history_bars, warmup))
    if sc.htf_timeframe:
        rep.check(f"상위봉 {sc.htf_timeframe}", bars(sc.htf_timeframe, sc.htf_history_bars, 0))
    rep.check("서버 시각", server_time)


# -- 연결 감시 ----------------------------------------------------------------------------
def watch(rep: Report, mt5, seconds: float) -> None:
    rep.line(f"\n[감시] {seconds:g}초 동안 2초마다 확인합니다. 인터넷을 잠깐 끊었다 다시 연결해 보세요. (Ctrl+C 로 중지)")

    def sample():
        info = mt5.terminal_info()
        connected = None if info is None else info.connected
        rows = mt5.positions_get()
        error = mt5.last_error()
        value = f"connected={connected}, 포지션 {kind(rows)}, last_error={error}"
        if connected:
            return value, *judge_query(rows, error)
        if rows is None and error[0] != MT5_OK:
            return value, OK, "끊긴 것을 봇이 조회 실패로 알아봅니다"
        return value, DIFF, "끊겼는데 조회는 성공으로 보입니다. 봇이 끊긴 것을 알지 못합니다"

    end = time.monotonic() + seconds
    while True:
        rep.check(f"{datetime.now():%H:%M:%S}", sample)
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(WATCH_STEP, left))


def disconnect(rep: Report, broker: MT5Broker) -> None:
    try:
        broker.shutdown()
    except Exception as exc:
        rep.line(f"MT5 연결 종료 실패: {type(exc).__name__}. 위 점검 결과에는 영향이 없습니다")


def connect(rep: Report, terminal_path: str) -> MT5Broker | None:
    broker = None
    try:
        broker = MT5Broker(terminal_path, os.environ.get("MT5_LOGIN"), os.environ.get("MT5_PASSWORD"),
                           os.environ.get("MT5_SERVER"))
        broker.mt5 = ReadOnlyMT5(broker.mt5)
        broker.connect()
        return broker
    except BrokerError as exc:
        reason = str(exc)
    except Exception as exc:  # 오류 문구에 계좌 번호가 들어갈 수 있어 종류만 적는다
        reason = f"{type(exc).__name__} (환경변수 MT5_LOGIN 은 숫자여야 합니다)"
    if broker is not None:
        disconnect(rep, broker)
    rep.line(f"\n연결 실패: {reason}\n\n{HELP}")
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="MT5 응답 점검 (주문을 보내지 않음)")
    ap.add_argument("--config", help="설정 파일 (기본: config.yaml, 없으면 config.example.yaml)")
    ap.add_argument("--watch", type=float, default=0, metavar="초",
                    help="점검 뒤 이 시간 동안 2초마다 연결 상태와 포지션 조회 응답을 출력")
    args = ap.parse_args(argv)
    if not 0 <= args.watch < float("inf"):
        ap.error("--watch 는 0 이상의 초여야 합니다")
    if hasattr(sys.stdout, "reconfigure"):  # 콘솔이 표시하지 못하는 글자 때문에 멈추지 않게
        sys.stdout.reconfigure(errors="replace")

    path = Path(args.config) if args.config else HERE / "config.yaml"
    if not args.config and not path.exists():
        path = HERE / "config.example.yaml"

    rep = Report(HERE / "logs" / "mt5_check.txt")
    broker = None
    try:
        rep.line(f"MT5 응답 점검 {datetime.now():%Y-%m-%d %H:%M:%S}\n{NOTICE}\n설정 파일: {path.name}")
        cfg = None
        try:
            cfg = read_config(path)
        except ConfigError as exc:
            rep.item("설정 읽기", path.name, DIFF, f"{exc}. 종목 점검은 건너뜁니다")
        except Exception as exc:  # 파일 내용이 오류 문구에 섞일 수 있어 종류만 적는다
            rep.item("설정 읽기", path.name, DIFF, f"{type(exc).__name__}. 종목 점검은 건너뜁니다")

        broker = connect(rep, cfg.terminal_path if cfg else "")
        if broker is None:
            return 1
        check_terminal(rep, broker.mt5)
        check_account(rep, broker.mt5)
        found = []
        for sc in cfg.symbols if cfg else ():
            rep.line(f"\n[3] 종목 {sc.key}")
            hit = find_symbol(rep, broker, sc)
            if hit:
                found.append((sc, hit[0]))
                check_symbol(rep, broker, cfg, sc, *hit)
        check_queries(rep, broker, found[0][1] if found else None)
        for sc, name in found:
            rep.line(f"\n[5] 시세 {sc.key} ({name})")
            check_rates(rep, broker, cfg, sc, name)
        if args.watch:
            watch(rep, broker.mt5, args.watch)
        rep.line("\n결과: " + ", ".join(f"{k} {v}건" for k, v in rep.counts.items()))
        return 0
    except KeyboardInterrupt:
        rep.line("\n사용자가 중지했습니다")
        return 0
    finally:
        if broker is not None:
            disconnect(rep, broker)
        if rep.file:
            print(f"저장한 파일: {rep.path}")
        rep.close()


if __name__ == "__main__":
    sys.exit(main())
