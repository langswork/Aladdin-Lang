"""回测引擎确定性测试(合成数据,不访问网络)。"""

import numpy as np
import pandas as pd

from mini_aladdin.backtest.engine import (grid_weights, month_end_dates, perf_metrics,
                                          pit_financial, run_backtest)

WEIGHTS = {"fundamental": 0.4, "technical": 0.3, "risk": 0.3}


def make_dates(n=260, start="2025-01-01"):
    return [d.strftime("%Y-%m-%d") for d in pd.bdate_range(start, periods=n)]


def make_quotes(dates, daily_ret):
    close = 100 * np.cumprod([1 + daily_ret] * len(dates))
    return pd.DataFrame({"trade_date": dates, "close": close,
                         "open": close, "high": close, "low": close,
                         "volume": [1e6] * len(dates), "amount": [1e8] * len(dates)})


class TestMonthEnd:
    def test_last_trade_day_per_month(self):
        dates = make_dates(60)
        ends = month_end_dates(dates)
        assert all(e in dates for e in ends)
        months = [e[:7] for e in ends]
        assert months == sorted(set(months))


class TestPitFinancial:
    def test_deadline_blocks_fresh_report(self):
        fins = [{"report_date": "2025-03-31", "v": 1}, {"report_date": "2025-06-30", "v": 2}]
        got = pit_financial(fins, "2025-07-10")
        assert got["v"] == 1  # 半年报法定截止 08-31,7 月还看不到
        got2 = pit_financial(fins, "2025-09-05")
        assert got2["v"] == 2  # 过了 08-31 才可用

    def test_none_before_first(self):
        assert pit_financial([{"report_date": "2025-03-31"}], "2025-04-01") is None

    def test_annual_blocked_until_april30(self):
        # 旧"报告期+45天"口径 02-15 就可用,前视两个半月;法定截止是次年 04-30
        fins = [{"report_date": "2024-12-31", "v": 1}]
        assert pit_financial(fins, "2025-02-20") is None
        got = pit_financial(fins, "2025-05-05")
        assert got["v"] == 1


class TestRunBacktest:
    def test_picks_winner(self):
        dates = make_dates(120)
        quotes = {"UP": make_quotes(dates, 0.004), "DOWN": make_quotes(dates, -0.003)}
        rebal = month_end_dates(dates)[:-1]
        # UP 股三维分恒定更高 -> top1 应始终持有 UP,净值上涨
        hist = {d: {"UP": {"fundamental": 90, "technical": 90, "risk": 90},
                    "DOWN": {"fundamental": 10, "technical": 10, "risk": 10}} for d in rebal}
        bt = run_backtest(hist, quotes, dates, WEIGHTS, top_n=1)
        assert bt["nav"][-1] > 1.2
        assert all(h == ["UP"] for h in bt["holdings"].values())

    def test_weights_change_selection(self):
        dates = make_dates(90)
        quotes = {"A": make_quotes(dates, 0.001), "B": make_quotes(dates, 0.001)}
        rebal = month_end_dates(dates)[:-1]
        hist = {d: {"A": {"fundamental": 90, "technical": 10, "risk": 50},
                    "B": {"fundamental": 10, "technical": 90, "risk": 50}} for d in rebal}
        bt_f = run_backtest(hist, quotes, dates, {"fundamental": 0.8, "technical": 0.1, "risk": 0.1}, 1)
        bt_t = run_backtest(hist, quotes, dates, {"fundamental": 0.1, "technical": 0.8, "risk": 0.1}, 1)
        assert all(h == ["A"] for h in bt_f["holdings"].values())
        assert all(h == ["B"] for h in bt_t["holdings"].values())


class TestMetrics:
    def test_positive_trend(self):
        dates = make_dates(250)
        rng = np.random.default_rng(3)
        nav = list(np.cumprod(1.001 + rng.normal(0, 0.002, 250)))
        m = perf_metrics(dates, nav)
        assert m["ann_return"] > 0.15
        assert m["sharpe"] > 2

    def test_known_drawdown(self):
        dates = make_dates(100)
        nav = [1.0] * 50 + [0.8] * 50
        m = perf_metrics(dates, nav)
        assert abs(m["max_drawdown"] - 0.2) < 1e-9


class TestGrid:
    def test_grid_sums_to_one(self):
        for w in grid_weights():
            assert abs(sum(w.values()) - 1.0) < 1e-9
            assert all(v >= 0.1 - 1e-9 for v in w.values())
        assert len(grid_weights()) == 36
