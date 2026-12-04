"""2026-09-18 全量审查第二批/第三批评分语义的回归测试。

锁定:"缺失≠中性"下沉到子项/维度层、覆盖率判据、LLM 返回值校验、
五维权重校验、risk_floor 门槛的可用性语义、催化剂周扫描守卫。
"""

import datetime as dt

import numpy as np
import pandas as pd
import pytest

from mini_aladdin.llm.base import validate_llm_output
from mini_aladdin.scoring.composite import (
    composite_score_available as composite_score,
    decide_signal,
)
from mini_aladdin.scoring.fundamental import score_fundamental_pool
from mini_aladdin.scoring.policy import score_policy
from mini_aladdin.scoring.risk import score_risk_pool
from mini_aladdin.scoring.sentiment import score_sentiment
from mini_aladdin.scoring.technical import score_technical

WEIGHTS = {"fundamental": 0.42, "policy": 0.20, "sentiment": 0.10,
           "technical": 0.07, "risk": 0.21}
SIGNAL_CFG = {"buy_candidate": 75, "risk_floor": 60, "watch": 60, "quality_floor": 65}


def make_quotes(n=300, trend=0.001, seed=7, amount=2e8):
    rng = np.random.default_rng(seed)
    close = 100 * np.cumprod(1 + trend + rng.normal(0, 0.015, n))
    dates = pd.bdate_range("2025-01-01", periods=n).strftime("%Y-%m-%d")
    return pd.DataFrame({
        "trade_date": dates,
        "close": close,
        "open": close * (1 + rng.normal(0, 0.003, n)),
        "high": close * 1.01, "low": close * 0.99,
        "volume": rng.uniform(1e6, 2e6, n),
        "amount": np.full(n, amount),
    })


class TestValidateLLMOutput:
    def test_bad_label_raises(self):
        with pytest.raises(ValueError):
            validate_llm_output({"score": 80, "label": "利好", "confidence": 0.9})

    def test_nan_raises(self):
        with pytest.raises(ValueError):
            validate_llm_output({"score": float("nan"), "label": "positive", "confidence": 0.9})

    def test_clamps(self):
        out = validate_llm_output({"score": 150, "label": "negative",
                                   "confidence": 1.5, "reason": "x" * 200})
        assert out["score"] == 100.0
        assert out["confidence"] == 1.0
        assert len(out["reason"]) == 100


class TestFundamentalCoverage:
    def test_dead_metric_dropped_and_renormalized(self):
        # 毛利率/研发强度全池 NULL(审计场景):剔除,分数由剩余四项决定
        out = score_fundamental_pool({
            "A": {"revenue_yoy": 50, "profit_yoy": 60, "gross_margin": None,
                  "rd_intensity": None, "ocf_to_profit": 1.2, "debt_ratio": 30},
            "B": {"revenue_yoy": -10, "profit_yoy": -20, "gross_margin": None,
                  "rd_intensity": None, "ocf_to_profit": 0.2, "debt_ratio": 70},
        })
        assert "gross_margin" not in out["A"]["detail"]
        assert "rd_intensity" not in out["A"]["detail"]
        assert out["A"]["available"] is True
        assert out["A"]["score"] > out["B"]["score"]

    def test_all_missing_unavailable(self):
        out = score_fundamental_pool({"A": None, "B": None})
        assert out["A"]["available"] is False
        assert out["B"]["available"] is False


class TestRiskCoverage:
    def test_liquidity_is_informative(self):
        # 成交额差异巨大 -> 流动性分必须分层(旧实现全池恒 100)
        liquid = make_quotes(amount=2e9)
        illiquid = make_quotes(amount=2e6, seed=11)
        out = score_risk_pool({"L": liquid, "I": illiquid})
        assert out["L"]["available"] and out["I"]["available"]
        assert out["L"]["detail"]["liquidity_score"] > out["I"]["detail"]["liquidity_score"]

    def test_all_missing_unavailable(self):
        q = make_quotes(n=10)  # 样本不足,波动/回撤/流动性全 None
        out = score_risk_pool({"A": q})
        assert out["A"]["available"] is False


class TestTechnicalAvailable:
    def test_too_short_history_unavailable(self):
        # 12 根 K 线:所有子项缺失 -> available=False(旧实现给 50 分当可用维度)
        out = score_technical(make_quotes(n=12))
        assert out["available"] is False


class TestPolicyKeywords:
    def test_empty_keywords_unavailable(self):
        ev = [{"pub_date": "2026-09-17", "title": "新闻", "raw_text": "内容"}]
        out = score_policy(ev, [], ["制裁"], dt.date(2026, 9, 18))
        assert out["available"] is False


class TestSentimentWindowEmpty:
    def test_media_missing_score_from_heat(self):
        # 有新闻但都在 14 天窗口外:media 缺失,只按热度打分(旧实现 50 占位)
        news = [{"pub_date": "2026-08-01", "label": "positive"}] * 5
        out = score_sentiment(news, dt.date(2026, 9, 18),
                              lookback_days=14, heat_short=7, heat_long=30)
        assert out["available"] is True
        assert out["detail"]["media_score"] is None
        assert 0 <= out["score"] <= 100


class TestCompositeValidation:
    def test_three_dim_weights_rejected(self):
        # 回测三维权重贴进 config 必须显式报错,不能静默丢政策/舆情(审计发现)
        with pytest.raises(ValueError):
            composite_score({k: 80.0 for k in WEIGHTS},
                            {"fundamental": 0.6, "technical": 0.1, "risk": 0.3},
                            {k: True for k in WEIGHTS})

    def test_risk_floor_bypassed_when_risk_unavailable(self):
        assert decide_signal(80, 50.0, SIGNAL_CFG, risk_available=False,
                             fundamental_score=80) == "买入"
        assert decide_signal(80, 50.0, SIGNAL_CFG, fundamental_score=80) == "观察"  # 有风险数据时门槛生效


class TestCatalystShouldScan:
    def test_empty_table_scans(self, monkeypatch):
        from mini_aladdin.research import catalyst
        monkeypatch.setattr(catalyst, "get_db", lambda: _FakeDb())
        assert catalyst.should_scan() is True

    def test_recent_scan_skips(self, monkeypatch):
        from mini_aladdin.research import catalyst
        recent = dt.datetime.now().isoformat(timespec="seconds")
        monkeypatch.setattr(catalyst, "get_db", lambda: _FakeDb(max_created_at=recent))
        assert catalyst.should_scan() is False


class _FakeDb:
    def __init__(self, max_created_at=None):
        self._m = max_created_at

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a, **k):
        return self

    def fetchone(self):
        return {"m": self._m}
