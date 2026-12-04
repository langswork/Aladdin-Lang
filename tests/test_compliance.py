"""合规检查模块(需求第 9 节)确定性用例。"""

import datetime as dt

from mini_aladdin import DISCLAIMER
from mini_aladdin.compliance import run_checks

CFG = {
    "portfolio": {"target_capital": 1_000_000},
    "compliance": {"blacklist": ["600000", "内幕股份"],
                   "disclosure_window_days": 10, "min_holding_days": 5},
}
TODAY = dt.date(2026, 7, 6)  # 不在披露窗口


def _suggestion(close=100.0, lo=None, hi=None, position_pct=0.15):
    return {"direction": "buy", "last_close": close,
            "price_low": lo if lo is not None else round(close * 0.98, 2),
            "price_high": hi if hi is not None else round(close * 1.02, 2),
            "position_pct": position_pct,
            "batches": [position_pct * b for b in (0.4, 0.3, 0.3)]}


def test_normal_buy_passes():
    r = run_checks("000977", "浪潮信息", _suggestion(), CFG, stock_status="active",
                   last_trade_date="2026-07-06", market_date="2026-07-06", today=TODAY)
    assert r["passed"] and r["blocked_reasons"] == []
    assert r["disclaimer"] == DISCLAIMER


def test_st_stock_blocked():
    r = run_checks("600001", "*ST某某", _suggestion(), CFG, today=TODAY)
    assert not r["passed"]
    assert any("风险警示" in x for x in r["blocked_reasons"])


def test_st_prefix_variants_blocked():
    for name in ("ST海航", "*ST海航", "S*ST海航", "SST海航"):
        r = run_checks("600001", name, _suggestion(), CFG, today=TODAY)
        assert not r["passed"], name
        assert any("风险警示" in x for x in r["blocked_reasons"]), name


def test_st_substring_in_normal_name_passes():
    """名称含 ST 子串的正常公司(如贝斯特)不应被误判为风险警示。"""
    r = run_checks("300580", "贝斯特", _suggestion(), CFG, today=TODAY)
    assert r["passed"], r["blocked_reasons"]
    assert not any("风险警示" in x for x in r["blocked_reasons"])


def test_delist_name_matches_only_prefix_or_suffix():
    for name in ("退市海航", "海航退"):
        r = run_checks("600001", name, _suggestion(), CFG, today=TODAY)
        assert not r["passed"], name
        assert any("退市整理" in x for x in r["blocked_reasons"]), name
    # "退"出现在名称中间不是退市标志
    r = run_checks("600001", "海退科技", _suggestion(), CFG, today=TODAY)
    assert r["passed"], r["blocked_reasons"]


def test_suspected_suspension_blocked():
    r = run_checks("000977", "浪潮信息", _suggestion(), CFG,
                   last_trade_date="2026-07-01", market_date="2026-07-06", today=TODAY)
    assert not r["passed"]
    assert any("停牌" in x for x in r["blocked_reasons"])


def test_blacklist_blocked_by_code_and_name():
    assert not run_checks("600000", "浦发银行", _suggestion(), CFG, today=TODAY)["passed"]
    assert not run_checks("000001", "内幕股份", _suggestion(), CFG, today=TODAY)["passed"]


def test_price_band_main_board_blocked():
    # 主板 ±10%:price_high 超出
    r = run_checks("000977", "浪潮信息", _suggestion(close=100, hi=111.0), CFG, today=TODAY)
    assert not r["passed"]
    assert any("涨跌幅" in x for x in r["blocked_reasons"])


def test_price_band_star_market_20pct_ok():
    # 同样的区间在科创板 ±20% 内 -> 通过
    r = run_checks("688256", "寒武纪", _suggestion(close=100, hi=111.0), CFG, today=TODAY)
    assert r["passed"]
    # 且带板块权限提示
    notes = [c["note"] for c in r["checks"] if c["item"] == "板块权限/价格笼子"]
    assert "科创板" in notes[0]


def test_min_lot_blocked_for_tiny_position():
    # 100万 * 0.05% * 最小批40% = 200元,不足100股*100元
    r = run_checks("000977", "浪潮信息", _suggestion(position_pct=0.0005), CFG, today=TODAY)
    assert not r["passed"]
    assert any("100 股" in x for x in r["blocked_reasons"])


def test_disclosure_window_warns_but_passes():
    r = run_checks("000977", "浪潮信息", _suggestion(), CFG, today=dt.date(2026, 4, 25))
    assert r["passed"]
    assert any("披露截止" in w for w in r["warnings"])


def test_short_swing_buy_after_recent_sell_warns():
    r = run_checks("000977", "浪潮信息", _suggestion(), CFG, today=TODAY,
                   last_fill={"direction": "sell", "filled_at": "2026-07-04"})
    assert r["passed"]
    assert any("短线反向" in w for w in r["warnings"])
