"""建议持有时间模块测试。"""

from mini_aladdin.scoring.holding import driver_structure, suggest_holding

WEIGHTS = {"fundamental": 0.30, "policy": 0.20, "sentiment": 0.15, "technical": 0.15, "risk": 0.20}


def dims(f=50, p=50, s=50, t=50, r=70):
    return {"fundamental": f, "policy": p, "sentiment": s, "technical": t, "risk": r}


class TestDriverStructure:
    def test_shares_sum_to_one(self):
        ds = driver_structure(dims(), WEIGHTS)
        assert abs(ds["slow_share"] + ds["fast_share"] - 1.0) < 0.01

    def test_risk_excluded_from_attribution(self):
        a = driver_structure(dims(r=10), WEIGHTS)
        b = driver_structure(dims(r=90), WEIGHTS)
        assert a["slow_share"] == b["slow_share"]


class TestSuggestHolding:
    def test_avoid_signal_means_no_holding(self):
        out = suggest_holding(dims(), WEIGHTS, "回避")
        assert out["horizon"] == "none"

    def test_sell_signal_means_exit(self):
        out = suggest_holding(dims(), WEIGHTS, "卖出")
        assert out["horizon"] == "none"
        assert out["label"].startswith("卖出")

    def test_wait_signal_waits_for_better_price(self):
        out = suggest_holding(dims(f=80, p=70), WEIGHTS, "等待")
        assert out["horizon"] == "wait"
        assert "等待" in out["label"]

    def test_fundamental_driven_is_long(self):
        out = suggest_holding(dims(f=90, p=80, s=40, t=40), WEIGHTS, "买入")
        assert out["horizon"] == "long"

    def test_technical_driven_is_short(self):
        out = suggest_holding(dims(f=40, p=40, s=85, t=90), WEIGHTS, "观察")
        assert out["horizon"] == "short"

    def test_balanced_is_medium(self):
        out = suggest_holding(dims(f=70, p=70, s=70, t=70), WEIGHTS, "买入")
        assert out["horizon"] == "medium"

    def test_always_has_exit_rules(self):
        for sig in ("买入", "观察", "等待", "回避", "卖出"):
            assert suggest_holding(dims(), WEIGHTS, sig)["exit_rules"]

    def test_stop_price_from_quotes(self):
        import numpy as np
        import pandas as pd
        n = 60
        close = pd.Series(np.linspace(100, 120, n))
        q = pd.DataFrame({"close": close, "high": close * 1.02, "low": close * 0.98})
        out = suggest_holding(dims(f=80, p=80), WEIGHTS, "买入", quotes=q, stop_loss_pct=0.12)
        last = float(close.iloc[-1])
        assert out["stop_price"] is not None
        assert last * 0.85 < out["stop_price"] < last

    def test_high_vol_stop_takes_the_stricter_price(self):
        """高波动标的 2×ATR 宽于固定比例时,必须取更严(更高)的那一侧。

        这里 ATR14=4.00,现价 10 → 现价-2×ATR = 2.00(回撤 80%),固定止损 = 8.80(12%)。
        旧代码用 min 取到 2.00,把止损放宽了 6.8 倍,文案却写着"取严"。
        上面那条 test_stop_price_from_quotes 对 min/max 都能通过,抓不到这个反向。
        """
        import numpy as np
        import pandas as pd
        from mini_aladdin.scoring.utils import atr
        close = pd.Series(np.full(60, 10.0))
        q = pd.DataFrame({"close": close, "high": close + 2.0, "low": close - 2.0})
        out = suggest_holding(dims(f=80, p=80), WEIGHTS, "买入",
                              quotes=q, stop_loss_pct=0.12)
        last, pct = 10.0, 0.12
        a = float(atr(q, 14).iloc[-1])
        assert last - 2 * a < last * (1 - pct), "样本构造失败:2×ATR 应宽于固定止损"
        assert out["stop_price"] == round(last * (1 - pct), 2)
        assert out["stop_price"] > last - 2 * a, "取到了更松的那一侧"

    def test_low_vol_stop_still_uses_tighter_atr_side(self):
        """低波动时 2×ATR 比固定比例更近,应取 ATR 那一侧。"""
        import numpy as np
        import pandas as pd
        close = pd.Series(np.full(60, 10.0))
        q = pd.DataFrame({"close": close, "high": close + 0.05, "low": close - 0.05})
        out = suggest_holding(dims(f=80, p=80), WEIGHTS, "买入",
                              quotes=q, stop_loss_pct=0.12)
        assert out["stop_price"] > 10.0 * (1 - 0.12)
