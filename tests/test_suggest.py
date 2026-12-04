"""建议单模块测试。"""

import datetime as dt

import numpy as np
import pandas as pd

from mini_aladdin.execution.suggest import build_suggestion

TODAY = dt.date(2026, 7, 4)


def make_quotes(n=60, close0=100.0, amount=5e8):
    rng = np.random.default_rng(11)
    close = close0 * np.cumprod(1 + rng.normal(0.001, 0.01, n))
    return pd.DataFrame({"close": close, "high": close * 1.02, "low": close * 0.98,
                         "amount": [amount] * n})


class TestBuildSuggestion:
    def test_basic_fields(self):
        s = build_suggestion("000001", make_quotes(), 1_000_000, 0.15, today=TODAY)
        assert s["direction"] == "buy"
        assert s["price_low"] < s["last_close"] < s["price_high"]
        assert s["stop_loss"] < s["last_close"]
        assert abs(sum(s["batches"]) - s["position_pct"]) < 1e-6
        assert s["valid_until"] == "2026-07-09"

    def test_stop_loss_floor(self):
        s = build_suggestion("000001", make_quotes(), 1_000_000, 0.15, stop_loss_pct=0.12, today=TODAY)
        assert s["stop_loss"] >= round(s["last_close"] * 0.88 - 0.01, 2)

    def test_liquidity_cap(self):
        # 日均成交额仅100万,2%×3批=6万 << 15%仓位(15万) -> 仓位被下调
        s = build_suggestion("000001", make_quotes(amount=1e6), 1_000_000, 0.15, today=TODAY)
        assert s["position_pct"] < 0.15
        assert s["note"] is not None

    def test_short_history_returns_none(self):
        assert build_suggestion("000001", make_quotes(n=5), 1_000_000, 0.15) is None
