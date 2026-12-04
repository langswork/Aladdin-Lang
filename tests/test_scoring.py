"""打分函数确定性测试(不访问网络,LLM 用 mock)。"""

import numpy as np
import pandas as pd
import pytest

from mini_aladdin.scoring.composite import (composite_score_available as composite_score,
                                            decide_signal, sticky_signal)
from mini_aladdin.scoring.fundamental import score_fundamental_pool
from mini_aladdin.scoring.technical import score_technical
from mini_aladdin.scoring.utils import fill_missing_score, macd, pool_percentile

WEIGHTS = {"fundamental": 0.30, "policy": 0.20, "sentiment": 0.15, "technical": 0.15, "risk": 0.20}
SIGNAL_CFG = {"buy_candidate": 75, "risk_floor": 60, "watch": 60, "quality_floor": 65}


def make_quotes(n=300, trend=0.001, seed=7):
    rng = np.random.default_rng(seed)
    close = 100 * np.cumprod(1 + trend + rng.normal(0, 0.015, n))
    return pd.DataFrame({
        "close": close,
        "open": close * (1 + rng.normal(0, 0.003, n)),
        "high": close * 1.01, "low": close * 0.99,
        "volume": rng.uniform(1e6, 2e6, n),
        "amount": close * rng.uniform(1e6, 2e6, n),
    })


class TestPoolPercentile:
    def test_ordering(self):
        pct = pool_percentile({"a": 10, "b": 20, "c": 30})
        assert pct["c"] > pct["b"] > pct["a"]

    def test_lower_better(self):
        pct = pool_percentile({"a": 10, "b": 30}, higher_better=False)
        assert pct["a"] > pct["b"]

    def test_missing_returns_none(self):
        pct = pool_percentile({"a": 10, "b": None, "c": 30})
        assert pct["b"] is None

    def test_all_missing(self):
        assert all(v is None for v in pool_percentile({"a": None}).values())


class TestFillMissing:
    def test_fills_with_80pct_median(self):
        filled, missing = fill_missing_score({"a": 60.0, "b": None, "c": 80.0})
        assert missing == ["b"]
        assert filled["b"] == pytest.approx(70.0 * 0.8)


class TestFundamental:
    def test_better_metrics_higher_score(self):
        strong = {"revenue_yoy": 50, "profit_yoy": 60, "gross_margin": 45,
                  "rd_intensity": 20, "ocf_to_profit": 1.2, "debt_ratio": 30}
        weak = {"revenue_yoy": -10, "profit_yoy": -20, "gross_margin": 15,
                "rd_intensity": 3, "ocf_to_profit": 0.2, "debt_ratio": 70}
        out = score_fundamental_pool({"S": strong, "W": weak})
        assert out["S"]["score"] > out["W"]["score"]

    def test_missing_financials_marked_filled(self):
        out = score_fundamental_pool({"A": {"revenue_yoy": 10, "profit_yoy": 5, "gross_margin": 30,
                                            "rd_intensity": None, "ocf_to_profit": 1.0, "debt_ratio": 40},
                                      "B": None})
        assert all(d["filled"] for d in out["B"]["detail"].values())


class TestTechnical:
    def test_uptrend_beats_downtrend(self):
        up = score_technical(make_quotes(trend=0.004))
        down = score_technical(make_quotes(trend=-0.004))
        assert up["score"] > down["score"]

    def test_score_in_range(self):
        s = score_technical(make_quotes())["score"]
        assert 0 <= s <= 100

    def test_short_history_notes_missing(self):
        out = score_technical(make_quotes(n=30))
        assert out["detail"]["ma_trend"] is None


class TestMacd:
    def test_shapes(self):
        close = make_quotes()["close"]
        dif, dea, hist = macd(close)
        assert len(dif) == len(close)
        assert np.allclose(hist.iloc[-1], (dif.iloc[-1] - dea.iloc[-1]) * 2)


class TestCompositeAndSignal:
    def test_composite_weighted_sum(self):
        dims = {k: 80.0 for k in WEIGHTS}
        available = {k: True for k in WEIGHTS}
        score, used = composite_score(dims, WEIGHTS, available)
        assert score == 80.0
        assert sum(used.values()) == pytest.approx(1.0)

    def test_missing_dimension_renormalizes_weights(self):
        """无数据维度剔除后,剩余维度权重归一化,不以中性分拖拽综合分。"""
        dims = {k: 80.0 for k in WEIGHTS}
        available = {k: True for k in WEIGHTS}
        available["policy"] = False
        score, used = composite_score(dims, WEIGHTS, available)
        assert score == 80.0
        assert "policy" not in used
        assert sum(used.values()) == pytest.approx(1.0)
        assert used["fundamental"] == pytest.approx(WEIGHTS["fundamental"] / (1 - WEIGHTS["policy"]), abs=1e-4)

    def test_no_dimension_available(self):
        dims = {k: 80.0 for k in WEIGHTS}
        score, used = composite_score(dims, WEIGHTS, {k: False for k in WEIGHTS})
        assert score == 0.0
        assert used == {}

    def test_buy(self):
        assert decide_signal(80, 70, SIGNAL_CFG, fundamental_score=75) == "买入"

    def test_quality_floor_blocks_buy(self):
        assert decide_signal(80, 70, SIGNAL_CFG, fundamental_score=60) == "观察"

    def test_high_score_low_risk_dim_blocks_buy(self):
        assert decide_signal(80, 50, SIGNAL_CFG, fundamental_score=75) == "观察"

    def test_watch_band(self):
        assert decide_signal(65, 70, SIGNAL_CFG, fundamental_score=75) == "观察"

    def test_avoid(self):
        assert decide_signal(50, 70, SIGNAL_CFG, fundamental_score=75) == "回避"

    def test_veto_overrides(self):
        assert decide_signal(90, 90, SIGNAL_CFG, veto=True, fundamental_score=90) == "回避"

    def test_veto_on_held_is_sell(self):
        assert decide_signal(90, 90, SIGNAL_CFG, veto=True, fundamental_score=90,
                             held=True) == "卖出"

    def test_held_below_watch_is_sell(self):
        assert decide_signal(50, 70, SIGNAL_CFG, fundamental_score=75, held=True) == "卖出"

    def test_wait_when_quality_but_price_stretched(self):
        cfg = dict(SIGNAL_CFG, buy_candidate=62, watch=51)
        assert decide_signal(62, 60, cfg, fundamental_score=70,
                             price_stretched=True) == "等待"

    def test_stretched_quality_does_not_bypass_wait(self):
        cfg = dict(SIGNAL_CFG, buy_candidate=62, watch=51)
        assert decide_signal(63, 60, cfg, fundamental_score=70,
                             price_stretched=True) == "等待"

    def test_buy_requires_no_stretch(self):
        cfg = dict(SIGNAL_CFG, buy_candidate=62, watch=51)
        assert decide_signal(63, 60, cfg, fundamental_score=70,
                             price_stretched=True) != "买入"


class TestStickySignal:
    """信号黏性:评级不随日频噪音逐日翻转(2026-09-19 用户反馈后新增)。"""

    def test_first_day_is_baseline(self):
        """无历史(首日/打分版本变更)直接采用原始信号。"""
        sig, blocked, note = sticky_signal("观察", "买入", None, [])
        assert sig == "观察" and not blocked and note is None

    def test_no_change_no_event(self):
        sig, blocked, note = sticky_signal("买入", "买入", "买入", ["买入"])
        assert sig == "买入" and not blocked and note is None

    def test_slow_lane_flips_immediately(self):
        """慢变量已实质转向:评级立即翻转,不等5天。"""
        sig, blocked, note = sticky_signal("观察", "观察", "买入", ["买入"])
        assert sig == "观察" and not blocked and "慢变量" in note

    def test_fast_noise_blocked_until_five_days(self):
        """慢变量没动时,快变量(情绪/技术)引起的转向被黏性拦截。"""
        sig, blocked, note = sticky_signal("观察", "买入", "买入", ["买入"])
        assert sig == "买入" and blocked and "未满" in note

    def test_flip_after_five_consecutive_days(self):
        """原始信号连续5个交易日同向 -> 确认翻转。"""
        history = ["观察", "观察", "观察", "观察"]  # 之前4天 + 今天 = 5天
        sig, blocked, note = sticky_signal("观察", "买入", "买入", history)
        assert sig == "观察" and not blocked and "连续 5" in note

    def test_whipsaw_resets_streak(self):
        """中途反弹回原信号,连计数清零。"""
        history = ["观察", "买入", "观察", "观察"]
        sig, blocked, _ = sticky_signal("观察", "买入", "买入", history)
        assert sig == "买入" and blocked

    def test_upgrade_also_needs_confirmation(self):
        """升级(观察->买入)同样需要5天确认,防止被一天噪声抬高。"""
        sig, blocked, _ = sticky_signal("买入", "观察", "观察", ["观察"])
        assert sig == "观察" and blocked

    def test_terminal_labels_apply_immediately(self):
        """回避/卖出是终态(否决/逻辑破坏),立即执行,不等确认期。"""
        for raw in ("回避", "卖出"):
            sig, blocked, note = sticky_signal(raw, "观察", "观察", ["观察"])
            assert sig == raw and not blocked and "立即" in note

    def test_wait_is_holdable(self):
        """等待不是终态:同样受黏性保护。"""
        sig, blocked, _ = sticky_signal("等待", "买入", "买入", ["买入"])
        assert sig == "买入" and blocked
