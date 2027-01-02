"""MT5 응답 점검 스크립트 (작업 20261230-03 의 G~L). 가짜 터미널로만 시험한다."""
import re
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

import check_mt5
from bot.broker import BrokerError
from fake_mt5 import FAR, T0, FakeMT5

ROOT = Path(__file__).resolve().parents[1]
SECRETS = ("987654321", "HONG-GILDONG", "54321.99", "54000.11")
CONFIG = """
symbols:
  - {key: NASDAQ, symbol: US100, lot: 0.1, max_spread_points: 300, strategies: [trend]}
  - {key: FUT, type: futures, root: MNQ, lot: 1, strategies: [trend]}
"""


class Terminal(FakeMT5):
    """점검에 쓰는 응답을 더한 가짜 터미널. order_send 가 불리면 실패한다."""

    __version__ = "5.0.5100"
    TIMEFRAME_H1 = 16385

    def __init__(self, *symbols, contracts=("MNQH27",)):
        super().__init__(*symbols, contracts=contracts)
        self.bars = 600
        self.connected = True
        self.trade_mode, self.margin_mode = 0, 2
        self.info = {}  # symbol_info 에서 바꿀 값
        self.silent_errors = False  # 실패해도 last_error 가 성공으로 남는 경우
        self.shutdowns = 0
        self.watch_steps = []  # positions_get 을 부를 때마다 하나씩 실행

    def initialize(self, *args, **kwargs):
        return True

    def shutdown(self):
        self.shutdowns += 1

    def order_send(self, req):
        self.requests.append(req)
        raise AssertionError("order_send 호출됨")

    def version(self):
        return (500, 5100, "01 Dec 2026")

    def terminal_info(self):
        return NS(connected=self.connected, trade_allowed=True, tradeapi_disabled=False)

    def account_info(self):
        return NS(login=987654321, name="HONG-GILDONG", server="Demo", balance=54321.99, equity=54000.11,
                  currency="USD", trade_mode=self.trade_mode, margin_mode=self.margin_mode)

    def _missing(self):
        self.error = (1, "Success") if self.silent_errors else (-4, "Not found")

    def symbol_info(self, symbol):
        if symbol not in self.symbols:
            return self._missing()
        base = dict(vars(super().symbol_info(symbol)), name=symbol, trade_exemode=2, trade_contract_size=1.0,
                    expiration_time=FAR if symbol in self.contracts else 0)
        return NS(**{**base, **self.info})

    def symbol_info_tick(self, symbol):
        if symbol not in self.symbols:
            return self._missing()
        tick = super().symbol_info_tick(symbol)
        tick.time = T0 + 900 * 700
        return tick

    def symbols_get(self, group=None):
        if group:
            return super().symbols_get(group)
        return tuple(NS(name=s) for s in sorted(self.symbols))

    def copy_rates_from_pos(self, symbol, *args):
        if symbol not in self.symbols:
            return self._missing()
        return super().copy_rates_from_pos(symbol, *args)

    def positions_get(self):
        if self.watch_steps:
            self.watch_steps.pop(0)()
        return super().positions_get()


@pytest.fixture
def run(monkeypatch, tmp_path, capsys):
    """점검을 돌려 (종료 코드, 출력). 결과 파일과 화면 출력이 같은지도 매번 확인한다."""
    for name in ("MT5_LOGIN", "MT5_PASSWORD", "MT5_SERVER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(check_mt5, "HERE", tmp_path)
    sleeps, clock = [], [0.0]

    def sleep(sec):
        sleeps.append(sec)
        clock[0] += sec

    monkeypatch.setattr(check_mt5, "time", NS(monotonic=lambda: clock[0], sleep=sleep))

    def _run(mt5, *argv, config=CONFIG):
        monkeypatch.setitem(sys.modules, "MetaTrader5", mt5)
        if config is not None:
            (tmp_path / "config.example.yaml").write_text(config, encoding="utf-8")
        code = check_mt5.main(list(argv))
        out = capsys.readouterr().out
        saved = (tmp_path / "logs" / "mt5_check.txt").read_text(encoding="utf-8-sig")
        assert out.startswith(saved)
        if isinstance(mt5, FakeMT5):
            assert mt5.requests == []  # I. 어떤 시험에서도 주문이 없다
        for secret in SECRETS:
            assert secret not in out
        return code, out
    _run.sleeps = sleeps
    return _run


def verdict(out, name, nth=0):
    return re.findall(rf"\[([^\]]+)\] {re.escape(name)}", out)[nth]


# -- G. 점검 항목 ------------------------------------------------------------------------
def test_healthy_terminal_reports_every_item(run):
    mt5 = Terminal("US100")
    code, out = run(mt5)
    assert code == 0 and mt5.shutdowns == 1 and "다름 0건, 확인 필요 1건" in out  # 기준이 없는 터미널 버전만
    for name in ("서버 연결", "알고리즘 매매 허용", "MetaTrader5 패키지 버전", "터미널 버전", "계좌 종류", "포지션 방식",
                 "통화", "종목 존재", "선택될 월물", "체결 방식", "주문 채움 방식", "수량", "최소 손절 거리", "계약 크기",
                 "현재 스프레드", "포지션 조회", "오늘 거래 내역 조회", "없는 종목 정보 조회", "M15 봉", "상위봉 H1", "서버 시각"):
        assert name in out
    assert "MNQH27, 만기 2100-01-01" in out and "20 포인트" in out and "빈 목록, last_error=(1, 'Success')" in out


def test_account_kind_is_reported(run):
    mt5 = Terminal("US100")
    mt5.trade_mode, mt5.margin_mode = 2, 0
    _, out = run(mt5)
    assert "2 (실계좌)" in out and "0 (네팅)" in out
    assert verdict(out, "계좌 종류") == verdict(out, "포지션 방식") == "확인 필요"


@pytest.mark.parametrize("info, item, expected", [
    ({"trade_exemode": 3}, "체결 방식", "확인 필요"),
    ({"filling_mode": 0}, "주문 채움 방식", "다름"),
    ({"filling_mode": 2}, "주문 채움 방식", "맞음"),
    ({"volume_min": 1.0, "volume_step": 1.0}, "수량", "다름"),  # 설정 0.1
    ({"trade_contract_size": 10.0}, "계약 크기", "다름"),
    ({"point": 0.0001}, "현재 스프레드", "다름"),  # 2000 포인트 > 300
])
def test_symbol_differences_are_flagged(run, info, item, expected):
    mt5 = Terminal("US100")
    mt5.info = info
    _, out = run(mt5)
    assert verdict(out, item) == expected


def test_missing_symbol_lists_at_most_ten_similar_names(run):
    mt5 = Terminal("USTEC", "EURUSD", *[f"US100.{i}" for i in range(12)])
    code, out = run(mt5)
    line = next(x for x in out.splitlines() if "비슷한 이름 후보" in x)
    assert code == 0 and verdict(out, "종목 존재") == "다름" and line.count("US100.") == 10 and "EURUSD" not in line
    assert verdict(out, "종목 존재", 1) == "맞음"  # 다음 종목은 계속 점검


def test_similar_names_uses_other_names_of_the_product():
    names = ["EURUSD", "USTEC", "GOLD", "XAUUSD.m", "NAS100"]
    assert set(check_mt5.similar_names("US100", names)) == {"USTEC", "NAS100"}
    assert check_mt5.similar_names("XAUUSD", names)[:2] == ["XAUUSD.m", "GOLD"]


def test_no_tradable_contract(run):
    code, out = run(Terminal("US100", contracts=()))
    assert code == 0 and verdict(out, "종목 존재", 1) == "다름" and "거래 가능한 월물" in out


@pytest.mark.parametrize("silent, expected", [(False, "맞음"), (True, "다름")])
def test_error_code_after_failed_query_is_judged(run, silent, expected):
    mt5 = Terminal("US100")
    mt5.silent_errors = silent
    _, out = run(mt5)
    for item in ("없는 종목 정보 조회", "없는 종목 호가 조회", "없는 종목 봉 조회"):
        assert verdict(out, item) == expected


def test_query_kinds():
    assert [check_mt5.kind(x) for x in (None, (), (1, 2))] == ["None", "빈 목록", "2건"]
    ok, bad = (1, "Success"), (-10004, "No IPC connection")
    assert [check_mt5.judge_query(r, e)[0] for r, e in ((None, ok), (None, bad), ((), ok), ((), bad))] == [
        "맞음", "다름", "맞음", "확인 필요"]


def test_unfinished_or_too_few_bars_are_flagged(run):
    mt5 = Terminal("US100")
    mt5.bars = 20
    assert verdict(run(mt5)[1], "M15 봉") == "다름"
    mt5.bars = 701  # 마지막 봉이 호가 시각에 막 시작됨
    assert verdict(run(mt5)[1], "M15 봉") == "다름"


# -- H. 감시 ---------------------------------------------------------------------------
def test_watch_shows_how_answers_change_when_disconnected(run):
    mt5 = Terminal("US100")

    def down_as_error():
        mt5.fail_positions = lambda call: True

    def down_as_empty():
        mt5.fail_positions = lambda call: False

    nothing = [lambda: None] * 3  # 앞의 두 번은 조회 응답 점검, 세 번째는 감시 첫 줄
    mt5.watch_steps = [*nothing, down_as_error, down_as_empty]
    states = iter([True] * 3 + [True, False, False, True, True])  # 터미널 점검 3번 + 감시 5번
    mt5.terminal_info = lambda: NS(connected=next(states), trade_allowed=True, tradeapi_disabled=False)
    _, out = run(mt5, "--watch", "7")
    lines = [x for x in out.splitlines() if "connected=" in x and re.search(r"\d\d:\d\d:\d\d", x)]
    assert run.sleeps == [2, 2, 2, 1] and len(lines) == 5
    assert [re.search(r"\[(.+?)\]", x)[1] for x in lines] == ["맞음", "맞음", "다름", "맞음", "맞음"]
    assert "connected=False, 포지션 None" in lines[1] and "connected=False, 포지션 빈 목록" in lines[2]


def test_no_watch_by_default(run):
    _, out = run(Terminal("US100"))
    assert run.sleeps == [] and "[감시]" not in out


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "abc"])
def test_bad_watch_value_is_rejected(value):
    with pytest.raises(SystemExit):
        check_mt5.main(["--watch", value])


# -- I. 주문 금지 -------------------------------------------------------------------------
def test_order_send_is_blocked_even_through_the_broker(run, monkeypatch):
    mt5, seen = Terminal("US100"), []
    monkeypatch.setattr(check_mt5, "check_terminal", lambda rep, wrapped: seen.append(wrapped))
    run(mt5)
    with pytest.raises(BrokerError, match="주문을 보내지 않습니다"):
        seen[0].order_send({})
    assert mt5.requests == []


def test_notice_mentions_market_watch(run):
    _, out = run(Terminal("US100"))
    assert "주문을 보내지 않습니다" in out and "종합시세" in out


# -- J. 실패해도 계속 -----------------------------------------------------------------------
@pytest.mark.parametrize("broken", [
    "terminal_info", "version", "symbols_get", "symbol_select", "symbol_info_tick", "positions_get",
    "history_deals_get", "copy_rates_from_pos", "symbol_info",
])
@pytest.mark.parametrize("how", ["raise", "none"])
def test_one_broken_answer_does_not_stop_the_rest(run, broken, how):
    mt5 = Terminal("US100")

    def fail(*args, **kwargs):
        if how == "raise":
            raise RuntimeError("고장")

    setattr(mt5, broken, fail)
    code, out = run(mt5)
    assert code == 0 and "[2] 계좌" in out and "[4] 조회 응답" in out and "\n결과: " in out


def test_missing_package_and_failed_connection_explain_what_to_do(run):
    code, out = run(None)
    assert code == 1 and "pip install MetaTrader5" in out and "로그인" in out
    mt5 = Terminal("US100")
    mt5.initialize = lambda *a, **k: False
    code, out = run(mt5)
    assert code == 1 and "initialize 실패" in out and "로그인" in out and mt5.shutdowns == 1


@pytest.mark.parametrize("connected", [True, False])
def test_failing_shutdown_does_not_hide_the_result(run, connected):
    mt5 = Terminal("US100")
    mt5.initialize = lambda *a, **k: connected

    def fail():
        raise RuntimeError("고장")

    mt5.shutdown = fail
    code, out = run(mt5)
    assert code == (0 if connected else 1) and "연결 종료 실패: RuntimeError" in out and "저장한 파일" in out
    assert ("\n결과: " if connected else "로그인") in out


def test_bad_login_variable_is_not_printed(run, monkeypatch):
    monkeypatch.setenv("MT5_LOGIN", "987654321x")
    code, out = run(Terminal("US100"))
    assert code == 1 and "MT5_LOGIN" in out


# -- K. 설정 ----------------------------------------------------------------------------
def test_own_config_is_preferred_and_live_without_phrase_is_accepted(run, tmp_path):
    own = tmp_path / "config.yaml"  # 임시 폴더의 시험용 파일
    text = "mode: {dry_run: false}\nsymbols: [{key: GOLD, symbol: XAUUSD}]\n"
    own.write_text(text, encoding="utf-8")
    code, out = run(Terminal("US100", "XAUUSD"))
    assert code == 0 and "설정 파일: config.yaml" in out and "종목 GOLD" in out and "종목 NASDAQ" not in out
    assert own.read_text(encoding="utf-8") == text


@pytest.mark.parametrize("config", ["symbols: []", "symbols: [", "- 1", "symbols: [{key: A}]"])
def test_bad_config_still_checks_terminal_and_account(run, config):
    code, out = run(Terminal("US100"), config=config)
    assert code == 0 and verdict(out, "설정 읽기") == "다름" and "계좌 종류" in out and "포지션 조회" in out


def test_shipped_example_config_is_readable():
    assert [s.key for s in check_mt5.read_config(ROOT / "config.example.yaml").symbols] == ["NASDAQ", "GOLD"]


# -- L. 배치 파일 --------------------------------------------------------------------------
def test_batch_file_format():
    data = (ROOT / "check_mt5.bat").read_bytes()
    assert data.isascii() and data.count(b"\n") == data.count(b"\r\n") > 5
    text = data.decode()
    assert "pip install" in text and "MetaTrader5" in text and "python check_mt5.py" in text
    assert text.rstrip().endswith("pause") and "run_bot" not in text
