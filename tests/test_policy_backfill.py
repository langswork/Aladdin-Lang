"""policy.missing_dates 回填日期选择(纯函数)测试。"""

import datetime as dt

from mini_aladdin.data.policy import missing_dates

TODAY = dt.date(2026, 9, 18)


def d(offset: int) -> str:
    return (TODAY - dt.timedelta(days=offset)).isoformat()


def test_all_missing_regular_window_then_capped_backfill():
    # 库全空:常规 7 天 + 回填上限 5 天(最近优先)
    out = missing_dates(set(), TODAY)
    assert out == [d(i) for i in range(1, 13)]


def test_gap_beyond_regular_window_gets_backfilled():
    # 常规窗口已满,更早的空档靠回填补,且每轮封顶
    existing = {d(i) for i in range(1, 8)}
    out = missing_dates(existing, TODAY)
    assert out == [d(i) for i in range(8, 13)]


def test_regular_missing_comes_before_backfill():
    # 常规窗口缺 d2;回填窗口 d8/d9 缺、d10/d11 已有
    existing = {d(1), d(3), d(4), d(5), d(6), d(7)} | {d(10), d(11)}
    out = missing_dates(existing, TODAY)
    assert out == [d(2), d(8), d(9), d(12), d(13), d(14)]


def test_backfill_cap_zero_disables_backfill():
    existing = {d(i) for i in range(1, 8)}
    out = missing_dates(existing, TODAY, backfill_per_run=0)
    assert out == []
