from pathlib import Path

import pytest

from bot.config import LIVE_CONFIRM_PHRASE, ConfigError, config_from_dict, load_config

ROOT = Path(__file__).resolve().parents[1]


def test_example_config_loads():
    cfg = load_config(ROOT / "config.example.yaml")
    assert cfg.dry_run is True
    assert [s.key for s in cfg.symbols] == ["NASDAQ", "GOLD"]
    assert cfg.params_for(cfg.symbols[0], "trend")["fast"] == 20


def base(**mode):
    return {"mode": mode, "symbols": [{"key": "A", "symbol": "US100", "lot": 0.1}]}


def test_live_requires_confirmation():
    with pytest.raises(ConfigError):
        config_from_dict(base(dry_run=False))
    cfg = config_from_dict(base(dry_run=False, live_confirm=LIVE_CONFIRM_PHRASE))
    assert cfg.dry_run is False


@pytest.mark.parametrize("sym", [
    {"key": "A", "type": "cfd", "lot": 1},  # symbol 없음
    {"key": "A", "type": "futures", "lot": 1},  # root 없음
    {"key": "A", "symbol": "X", "timeframe": "H1", "htf_timeframe": "M15"},
    {"key": "A", "symbol": "X", "strategies": ["nope"]},
    {"key": "A", "symbol": "X", "params": {"trend": {"fast": 60}}},  # fast >= slow
])
def test_invalid_symbol_configs(sym):
    with pytest.raises(ConfigError):
        config_from_dict({"symbols": [sym]})


def test_per_symbol_params_override():
    cfg = config_from_dict({
        "strategy_params": {"trend": {"adx_min": 20}},
        "symbols": [{"key": "A", "symbol": "X", "params": {"trend": {"adx_min": 30}}}],
    })
    assert cfg.params_for(cfg.symbols[0], "trend") == {"adx_min": 30}


CONFIG_YAML = "symbols: [{key: A, symbol: US100, lot: 0.1}]\nrisk: {%s}\n"


def load_risk(tmp_path, risk: str):
    """실제 파일처럼 YAML 문자열에서 읽는다."""
    path = tmp_path / "test_settings.yaml"
    path.write_text(CONFIG_YAML % risk, encoding="utf-8")
    return load_config(path).risk


@pytest.mark.parametrize("text, shown", [
    ("-3", "-3"),
    ("-0.01", "-0.01"),
    (".nan", "nan"),
    (".inf", "inf"),
    ("-.inf", "-inf"),
    ("100", "100"),
    ("150", "150"),
    pytest.param("1" + "0" * 400, "1000", id="huge_int"),  # float 로 바꿀 수 없는 큰 정수
    ("3%", "'3%'"),
    ('"3"', "'3'"),
    ("", "빈 값(null)"),
    ("null", "빈 값(null)"),
    ("true", "true"),
    ("false", "false"),
    ("[3]", "[3]"),
])
def test_bad_daily_max_loss_pct_is_rejected(tmp_path, text, shown):
    with pytest.raises(ConfigError) as err:
        load_risk(tmp_path, f"daily_max_loss_pct: {text}")
    msg = str(err.value)
    assert f"risk.daily_max_loss_pct 값이 잘못됐습니다: {shown}" in msg
    assert "예: 3.0" in msg and "끄려면 0" in msg
    assert ("음수 부호(-) 없이" in msg) == text.startswith("-")


@pytest.mark.parametrize("text, expected", [
    ("0", 0), ("0.0", 0), ("0.01", 0.01), ("3", 3), ("3.0", 3.0), ("99.99", 99.99),
])
def test_valid_daily_max_loss_pct_is_kept(tmp_path, text, expected):
    assert load_risk(tmp_path, f"daily_max_loss_pct: {text}").daily_max_loss_pct == expected


def test_daily_max_loss_pct_default_when_omitted(tmp_path):
    assert load_risk(tmp_path, "sl_atr_mult: 2.0").daily_max_loss_pct == 3.0
    assert config_from_dict(base()).risk.daily_max_loss_pct == 3.0
