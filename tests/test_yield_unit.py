"""V2.7:yfinance 股息率单位。纯函数,不访问网络。"""

from mini_aladdin.data.yield_unit import dividend_periods, normalize_dividend_yield, trailing_dps


def test_percent_like_values_are_not_scaled_again():
    # yfinance 1.7 实测原始值:微软 0.80、苹果 0.30、泡泡玛特 1.95
    assert normalize_dividend_yield(0.80) == 0.80
    assert normalize_dividend_yield(0.30) == 0.30
    assert normalize_dividend_yield(1.95) == 1.95
    assert normalize_dividend_yield(3.61) == 3.61


def test_already_double_counted_is_divided():
    assert normalize_dividend_yield(80) == 0.80
    assert normalize_dividend_yield(195) == 1.95


def test_old_decimal_api_still_scales():
    assert normalize_dividend_yield(0.008) == 0.80
    assert normalize_dividend_yield(0.04) == 4.0


def test_missing_and_negative():
    assert normalize_dividend_yield(None) is None
    assert normalize_dividend_yield(-1) is None


def test_token_dividend_does_not_synthesize_return():
    from mini_aladdin.scoring import v22
    r = v22.implied_return(0.26, 12.0, 8.0)
    assert r["adjustment"] == 0.0
    assert r["rate"] is None


def test_nuclear_annual_dividend_is_not_dropped():
    """中国核电 2025 年报 10派1.60 不能被两期中报 10派0.20 盖掉。"""
    plans = [
        {"report_date": "2026-06-30", "pretax_per_10": 0.2, "progress": "实施分配"},
        {"report_date": "2025-12-31", "pretax_per_10": 1.6, "progress": "实施分配"},
        {"report_date": "2025-06-30", "pretax_per_10": 0.2, "progress": "实施分配"},
        {"report_date": "2024-12-31", "pretax_per_10": 1.6, "progress": "实施分配"},
    ]
    dps = trailing_dps(plans, dividend_periods(2026, 12))
    assert dps == 0.2
    assert dividend_periods(2026, 12) == ["2025-12-31", "2025-06-30", "2026-06-30"]
